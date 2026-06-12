import smtplib
import os
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from dotenv import load_dotenv

load_dotenv()

SENDER = os.getenv("EMAIL_SENDER", "")
PASSWORD = os.getenv("EMAIL_PASSWORD", "")
RECIPIENT = os.getenv("EMAIL_RECIPIENT", "")


def send_alert(subject: str, body_html: str) -> bool:
    if not all([SENDER, PASSWORD, RECIPIENT]):
        print("[EMAIL] Variables manquantes dans le fichier .env")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = SENDER
        msg["To"] = RECIPIENT
        msg.attach(MIMEText(body_html, "html", "utf-8"))

        with smtplib.SMTP("smtp.gmail.com", 587) as server:
            server.starttls()
            server.login(SENDER, PASSWORD)
            server.sendmail(SENDER, RECIPIENT, msg.as_string())
        return True
    except Exception as e:
        print(f"[EMAIL ERROR] {e}")
        return False


def format_price_alert(alert: dict) -> str:
    color = "#16a34a" if alert["direction"] == "HAUSSE" else "#dc2626"
    label = "FORTE HAUSSE" if alert["direction"] == "HAUSSE" else "FORTE BAISSE"
    sign = "+" if alert["pct_change"] > 0 else ""
    return f"""
    <div style="background:#fafafa;border-left:5px solid {color};padding:16px;margin:14px 0;border-radius:4px;">
      <h3 style="margin:0 0 10px;color:{color};">[PRIX] {label} &mdash; {alert['ticker']}</h3>
      <table style="border-collapse:collapse;width:100%;">
        <tr><td style="padding:4px 8px;color:#555;">Variation</td>
            <td style="padding:4px 8px;font-size:20px;font-weight:bold;color:{color};">{sign}{alert['pct_change']}%</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Prix actuel</td>
            <td style="padding:4px 8px;font-weight:bold;">${alert['price_now']}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Prix précédent (1h)</td>
            <td style="padding:4px 8px;">${alert['price_before']}</td></tr>
      </table>
    </div>"""


def format_volume_alert(alert: dict) -> str:
    return f"""
    <div style="background:#fafafa;border-left:5px solid #7c3aed;padding:16px;margin:14px 0;border-radius:4px;">
      <h3 style="margin:0 0 10px;color:#7c3aed;">[WHALE] VOLUME ANORMAL &mdash; {alert['ticker']}</h3>
      <table style="border-collapse:collapse;width:100%;">
        <tr><td style="padding:4px 8px;color:#555;">Ratio volume</td>
            <td style="padding:4px 8px;font-size:20px;font-weight:bold;color:#7c3aed;">{alert['volume_ratio']}x la moyenne</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Volume aujourd'hui</td>
            <td style="padding:4px 8px;font-weight:bold;">{alert['current_volume']:,}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Volume moyen (20j)</td>
            <td style="padding:4px 8px;">{alert['avg_volume']:,}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Prix actuel</td>
            <td style="padding:4px 8px;">${alert['current_price']}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Valeur totale échangée</td>
            <td style="padding:4px 8px;font-weight:bold;">${alert['estimated_value']:,.0f}</td></tr>
      </table>
    </div>"""


def format_insider_alert(alert: dict) -> str:
    color = "#16a34a" if alert["transaction"] == "ACHAT" else "#dc2626"
    label = "NOUVEL ACHAT INSIDER" if alert["transaction"] == "ACHAT" else "NOUVELLE VENTE INSIDER"
    return f"""
    <div style="background:#fafafa;border-left:5px solid {color};padding:16px;margin:14px 0;border-radius:4px;">
      <h3 style="margin:0 0 10px;color:{color};">[INSIDER] {label} &mdash; {alert['ticker']}</h3>
      <table style="border-collapse:collapse;width:100%;">
        <tr><td style="padding:4px 8px;color:#555;">Personne</td>
            <td style="padding:4px 8px;font-weight:bold;">{alert['insider']}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Poste</td>
            <td style="padding:4px 8px;">{alert['position']}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Transaction</td>
            <td style="padding:4px 8px;font-weight:bold;color:{color};">{alert['transaction']}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Nombre d'actions</td>
            <td style="padding:4px 8px;">{alert['shares']:,}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Valeur</td>
            <td style="padding:4px 8px;font-weight:bold;">${alert['value']:,}</td></tr>
        <tr><td style="padding:4px 8px;color:#555;">Date</td>
            <td style="padding:4px 8px;">{alert['date']}</td></tr>
      </table>
    </div>"""


def build_email_body(price_alerts: list, volume_alerts: list, insider_alerts: list, timestamp: str) -> str:
    sections = (
        [format_price_alert(a) for a in price_alerts]
        + [format_volume_alert(a) for a in volume_alerts]
        + [format_insider_alert(a) for a in insider_alerts]
    )
    total = len(sections)
    joined = "".join(sections)
    return f"""
    <html>
    <body style="font-family:Arial,sans-serif;max-width:680px;margin:auto;color:#222;">
      <div style="background:#1e293b;padding:20px 24px;border-radius:8px 8px 0 0;">
        <h1 style="color:#fff;margin:0;font-size:20px;">Alertes Marché Boursier</h1>
        <p style="color:#94a3b8;margin:6px 0 0;">{timestamp} &mdash; {total} alerte(s) détectée(s)</p>
      </div>
      <div style="border:1px solid #e2e8f0;border-top:none;padding:16px 20px;border-radius:0 0 8px 8px;">
        {joined}
        <p style="color:#94a3b8;font-size:11px;margin-top:24px;border-top:1px solid #e2e8f0;padding-top:12px;">
          Agent IA — Surveillance automatique | Source: Yahoo Finance + SEC EDGAR<br>
          Ceci n'est pas un conseil financier.
        </p>
      </div>
    </body>
    </html>"""
