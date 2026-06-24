#!/usr/bin/env python3
"""
Reporte Diario Kommo CRM - Universidad Capital
Genera y envía por Gmail un reporte con métricas clave del pipeline.
"""

import os
import json
import requests
import smtplib
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

# ─────────────────────────────────────────────
#  CONFIGURACIÓN — llenar con tus datos reales
# ─────────────────────────────────────────────
KOMMO_SUBDOMAIN  = os.environ.get("KOMMO_SUBDOMAIN", "")   # ej: "universidadcapital"
KOMMO_TOKEN      = os.environ.get("KOMMO_TOKEN", "")        # Access token de la integración privada

GMAIL_USER       = os.environ.get("GMAIL_USER", "")         # tu-correo@gmail.com
GMAIL_APP_PASS   = os.environ.get("GMAIL_APP_PASS", "")     # contraseña de aplicación Gmail
EMAIL_TO         = os.environ.get("EMAIL_TO", "")           # destinatario(s), separados por coma

# Etapas del pipeline a monitorear (nombres exactos como están en Kommo)
ETAPAS_OBJETIVO = [
    "Prospecto Activo",
    "Nuevo Walk",
    "Cita Agendada",
    "Cita Concretada",
    "Ficha",
    "Lead Ganado",
    "Lead Perdido",
]

# ─────────────────────────────────────────────
#  CLIENTE KOMMO
# ─────────────────────────────────────────────
BASE_URL = f"https://{KOMMO_SUBDOMAIN}.kommo.com/api/v4"
HEADERS  = {
    "Authorization": f"Bearer {KOMMO_TOKEN}",
    "Content-Type": "application/json",
}

def get_all_pages(endpoint: str, params: dict = None) -> list:
    """Obtiene todos los registros paginados de un endpoint."""
    results = []
    page = 1
    params = params or {}
    while True:
        params["page"] = page
        params["limit"] = 250
        resp = requests.get(f"{BASE_URL}{endpoint}", headers=HEADERS, params=params)
        if resp.status_code == 204 or resp.status_code == 404:
            break
        resp.raise_for_status()
        data = resp.json()
        items = data.get("_embedded", {})
        # Los leads vienen en "leads", los contactos en "contacts"
        batch = items.get("leads", items.get("contacts", items.get("tasks", [])))
        if not batch:
            break
        results.extend(batch)
        if len(batch) < 250:
            break
        page += 1
    return results

def get_pipeline_stages() -> dict:
    """Devuelve un dict {stage_id: stage_name} de todos los pipelines."""
    resp = requests.get(f"{BASE_URL}/leads/pipelines", headers=HEADERS)
    resp.raise_for_status()
    data = resp.json()
    stages = {}
    for pipeline in data.get("_embedded", {}).get("pipelines", []):
        for stage in pipeline.get("_embedded", {}).get("statuses", []):
            stages[stage["id"]] = stage["name"]
    return stages

def get_users() -> dict:
    """Devuelve un dict {user_id: user_name}."""
    resp = requests.get(f"{BASE_URL}/users", headers=HEADERS)
    resp.raise_for_status()
    data = resp.json()
    return {u["id"]: u["name"] for u in data.get("_embedded", {}).get("users", [])}

# ─────────────────────────────────────────────
#  MÉTRICAS
# ─────────────────────────────────────────────
def get_leads_by_stage(stages: dict) -> dict:
    """Cuenta leads por etapa (solo las etapas objetivo)."""
    all_leads = get_all_pages("/leads", {"with": "contacts"})
    counts = {etapa: 0 for etapa in ETAPAS_OBJETIVO}
    for lead in all_leads:
        stage_name = stages.get(lead.get("status_id"), "")
        if stage_name in counts:
            counts[stage_name] += 1
    return counts

def get_leads_with_overdue_tasks() -> list:
    """Leads que tienen al menos una tarea vencida."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    tasks = get_all_pages("/tasks", {
        "filter[is_completed]": 0,
        "filter[task_type]": 1,
    })
    overdue_lead_ids = set()
    for task in tasks:
        complete_till = task.get("complete_till", 0)
        entity_type = task.get("entity_type", "")
        entity_id = task.get("entity_id")
        if complete_till and complete_till < now_ts and entity_type == "leads":
            overdue_lead_ids.add(entity_id)
    return list(overdue_lead_ids)

def get_leads_without_tasks() -> list:
    """Leads activos que NO tienen ninguna tarea pendiente asignada."""
    all_leads = get_all_pages("/leads", {"filter[is_deleted]": 0})
    leads_with_tasks_resp = get_all_pages("/tasks", {"filter[is_completed]": 0, "filter[entity_type]": "leads"})
    lead_ids_with_tasks = {t.get("entity_id") for t in leads_with_tasks_resp}
    no_task_leads = [
        lead for lead in all_leads
        if lead["id"] not in lead_ids_with_tasks
        and lead.get("status_id") not in [142, 143]  # excluye ganados/perdidos por defecto
    ]
    return no_task_leads

def get_expired_cita_agendada(stages: dict) -> list:
    """Leads en etapa 'Cita Agendada' cuya fecha de cita ya expiró."""
    now_ts = int(datetime.now(timezone.utc).timestamp())
    # El campo de fecha de cita suele guardarse en custom fields; también revisamos close_at
    stage_id = next((sid for sid, sname in stages.items() if sname == "Cita Agendada"), None)
    if not stage_id:
        return []
    all_leads = get_all_pages("/leads", {
        "filter[status_id]": stage_id,
        "with": "custom_fields_values",
    })
    expired = []
    for lead in all_leads:
        # Buscar en custom fields un campo de tipo fecha llamado "Fecha de cita" o similar
        fecha_cita = None
        for cf in lead.get("custom_fields_values") or []:
            field_name = cf.get("field_name", "").lower()
            if "cita" in field_name or "fecha" in field_name or "appointment" in field_name:
                values = cf.get("values", [{}])
                fecha_cita = values[0].get("value") if values else None
                break
        # Si no hay campo custom, usar close_at como proxy
        if fecha_cita is None:
            fecha_cita = lead.get("closest_task_at") or lead.get("updated_at")
        if fecha_cita and int(fecha_cita) < now_ts:
            expired.append({
                "id": lead["id"],
                "name": lead.get("name", "Sin nombre"),
                "fecha_cita": datetime.fromtimestamp(int(fecha_cita)).strftime("%d/%m/%Y %H:%M"),
            })
    return expired

# ─────────────────────────────────────────────
#  GENERADOR DE HTML
# ─────────────────────────────────────────────
def build_email_html(
    leads_by_stage: dict,
    overdue_count: int,
    no_task_count: int,
    expired_citas: list,
) -> str:
    today = datetime.now().strftime("%d de %B de %Y")
    # Colores por etapa
    stage_colors = {
        "Prospecto Activo":  "#4A90D9",
        "Nuevo Walk":        "#7B68EE",
        "Cita Agendada":     "#F5A623",
        "Cita Concretada":   "#27AE60",
        "Ficha":             "#1ABC9C",
        "Lead Ganado":       "#2ECC71",
        "Lead Perdido":      "#E74C3C",
    }

    stage_rows = ""
    for etapa in ETAPAS_OBJETIVO:
        count = leads_by_stage.get(etapa, 0)
        color = stage_colors.get(etapa, "#888")
        stage_rows += f"""
        <tr>
          <td style="padding:10px 16px; border-bottom:1px solid #f0f0f0;">
            <span style="display:inline-block;width:10px;height:10px;border-radius:50%;
                         background:{color};margin-right:8px;"></span>
            {etapa}
          </td>
          <td style="padding:10px 16px; border-bottom:1px solid #f0f0f0;
                     text-align:center; font-weight:700; color:{color}; font-size:18px;">
            {count}
          </td>
        </tr>"""

    expired_rows = ""
    if expired_citas:
        for c in expired_citas[:20]:  # máximo 20 en el correo
            expired_rows += f"""
            <tr>
              <td style="padding:8px 12px; border-bottom:1px solid #fde8e8; color:#555;">
                {c['name']}
              </td>
              <td style="padding:8px 12px; border-bottom:1px solid #fde8e8;
                         color:#E74C3C; font-weight:600;">
                {c['fecha_cita']}
              </td>
            </tr>"""
    else:
        expired_rows = """<tr><td colspan="2" style="padding:12px; color:#27AE60; text-align:center;">
            ✅ No hay citas expiradas
        </td></tr>"""

    return f"""
<!DOCTYPE html>
<html lang="es">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f4f6f9;font-family:'Segoe UI',Arial,sans-serif;">
  <table width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6f9;padding:32px 0;">
    <tr><td align="center">
      <table width="620" cellpadding="0" cellspacing="0"
             style="background:#ffffff;border-radius:12px;overflow:hidden;
                    box-shadow:0 2px 12px rgba(0,0,0,0.08);">

        <!-- HEADER -->
        <tr>
          <td style="background:linear-gradient(135deg,#1a237e 0%,#283593 100%);
                     padding:28px 32px; color:#fff;">
            <p style="margin:0;font-size:12px;opacity:0.75;letter-spacing:1px;
                      text-transform:uppercase;">Universidad Capital · Mercadotecnia</p>
            <h1 style="margin:6px 0 0;font-size:26px;font-weight:700;">
              📊 Reporte Diario CRM
            </h1>
            <p style="margin:4px 0 0;opacity:0.85;font-size:14px;">{today}</p>
          </td>
        </tr>

        <!-- ALERTAS RÁPIDAS -->
        <tr>
          <td style="padding:24px 32px 8px;">
            <table width="100%" cellpadding="0" cellspacing="0">
              <tr>
                <td width="48%" style="background:#fff8e1;border-radius:8px;
                           padding:16px;text-align:center;border:1px solid #ffe082;">
                  <p style="margin:0;font-size:28px;font-weight:800;color:#F5A623;">
                    {overdue_count}
                  </p>
                  <p style="margin:4px 0 0;font-size:12px;color:#888;">
                    ⏰ Tareas vencidas
                  </p>
                </td>
                <td width="4%"></td>
                <td width="48%" style="background:#fce4ec;border-radius:8px;
                           padding:16px;text-align:center;border:1px solid #f48fb1;">
                  <p style="margin:0;font-size:28px;font-weight:800;color:#E74C3C;">
                    {no_task_count}
                  </p>
                  <p style="margin:4px 0 0;font-size:12px;color:#888;">
                    📋 Sin tarea asignada
                  </p>
                </td>
              </tr>
            </table>
          </td>
        </tr>

        <!-- LEADS POR ETAPA -->
        <tr>
          <td style="padding:24px 32px 8px;">
            <h2 style="margin:0 0 12px;font-size:16px;color:#1a237e;
                       border-bottom:2px solid #e8eaf6;padding-bottom:8px;">
              Contactos por Etapa
            </h2>
            <table width="100%" cellpadding="0" cellspacing="0"
                   style="border-radius:8px;overflow:hidden;border:1px solid #f0f0f0;">
              <tr style="background:#f5f5f5;">
                <th style="padding:10px 16px;text-align:left;font-size:12px;
                           color:#888;font-weight:600;letter-spacing:0.5px;">ETAPA</th>
                <th style="padding:10px 16px;text-align:center;font-size:12px;
                           color:#888;font-weight:600;letter-spacing:0.5px;">CONTACTOS</th>
              </tr>
              {stage_rows}
            </table>
          </td>
        </tr>

        <!-- CITAS EXPIRADAS -->
        <tr>
          <td style="padding:24px 32px 8px;">
            <h2 style="margin:0 0 12px;font-size:16px;color:#C0392B;
                       border-bottom:2px solid #fde8e8;padding-bottom:8px;">
              🚨 Citas Agendadas Expiradas ({len(expired_citas)})
            </h2>
            <table width="100%" cellpadding="0" cellspacing="0"
                   style="border-radius:8px;overflow:hidden;border:1px solid #fde8e8;">
              <tr style="background:#fef9f9;">
                <th style="padding:8px 12px;text-align:left;font-size:12px;
                           color:#888;font-weight:600;">CONTACTO</th>
                <th style="padding:8px 12px;text-align:left;font-size:12px;
                           color:#888;font-weight:600;">FECHA CITA</th>
              </tr>
              {expired_rows}
            </table>
          </td>
        </tr>

        <!-- FOOTER -->
        <tr>
          <td style="padding:24px 32px;background:#f9f9f9;border-top:1px solid #eee;
                     text-align:center;">
            <p style="margin:0;font-size:11px;color:#aaa;">
              Generado automáticamente · Universidad Capital CRM · Kommo
            </p>
          </td>
        </tr>

      </table>
    </td></tr>
  </table>
</body>
</html>
"""

# ─────────────────────────────────────────────
#  ENVÍO DE CORREO
# ─────────────────────────────────────────────
def send_email(html_body: str, subject: str):
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = GMAIL_USER
    msg["To"]      = EMAIL_TO
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_USER, GMAIL_APP_PASS)
        server.sendmail(GMAIL_USER, EMAIL_TO.split(","), msg.as_string())
    print(f"✅ Reporte enviado a {EMAIL_TO}")

# ─────────────────────────────────────────────
#  MAIN
# ─────────────────────────────────────────────
def main():
    print("🔍 Consultando Kommo CRM...")

    stages = get_pipeline_stages()
    print(f"   Etapas encontradas: {len(stages)}")

    leads_by_stage = get_leads_by_stage(stages)
    print(f"   Leads por etapa: {leads_by_stage}")

    overdue_ids = get_leads_with_overdue_tasks()
    print(f"   Leads con tareas vencidas: {len(overdue_ids)}")

    no_task_leads = get_leads_without_tasks()
    print(f"   Leads sin tareas: {len(no_task_leads)}")

    expired_citas = get_expired_cita_agendada(stages)
    print(f"   Citas expiradas: {len(expired_citas)}")

    html = build_email_html(
        leads_by_stage=leads_by_stage,
        overdue_count=len(overdue_ids),
        no_task_count=len(no_task_leads),
        expired_citas=expired_citas,
    )

    today_str = datetime.now().strftime("%d/%m/%Y")
    send_email(html, subject=f"📊 Reporte CRM Universidad Capital · {today_str}")
    print("✅ Todo listo.")

if __name__ == "__main__":
    main()
