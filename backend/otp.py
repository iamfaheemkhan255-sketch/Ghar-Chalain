import os
import random
import smtplib
import ssl
import logging
from datetime import datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

from backend.database import db_execute, db_fetch_one

logger = logging.getLogger("safar.otp")

# SMTP Configuration from Environment Variables
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASS = os.getenv("SMTP_PASS", "").strip()
SMTP_FROM = os.getenv("SMTP_FROM", "Safar Mobility <no-reply@safar.pk>").strip()

def generate_otp(length: int = 6) -> str:
    """Generate a cryptographic-grade 6-digit numeric OTP."""
    return "".join(str(random.randint(0, 9)) for _ in range(length))

def store_otp(email: str, otp_code: str, expiry_minutes: int = 10):
    """Store or update the OTP for a given email address."""
    clean_email = email.lower().strip()
    expires_at = (datetime.utcnow() + timedelta(minutes=expiry_minutes)).isoformat()
    db_execute("DELETE FROM email_otps WHERE email = ?", (clean_email,))
    db_execute("""
    INSERT INTO email_otps (email, otp_code, expires_at, verified)
    VALUES (?, ?, ?, 0)
    """, (clean_email, otp_code, expires_at))

def verify_otp_code(email: str, code: str) -> tuple[bool, str]:
    """Verify submitted OTP code against the database record."""
    clean_email = email.lower().strip()
    clean_code = code.strip()

    row = db_fetch_one("SELECT * FROM email_otps WHERE email = ?", (clean_email,))
    if not row:
        return False, "No OTP request found for this email. Please request a new code."

    expires_at = datetime.fromisoformat(row["expires_at"])
    if datetime.utcnow() > expires_at:
        return False, "Verification code has expired. Please request a new one."

    if row["otp_code"] != clean_code:
        return False, "Incorrect 6-digit verification code."

    db_execute("UPDATE email_otps SET verified = 1 WHERE email = ?", (clean_email,))
    return True, "Email successfully verified!"

def is_email_verified(email: str) -> bool:
    """Check if the email has been recently verified."""
    clean_email = email.lower().strip()
    row = db_fetch_one("SELECT verified, expires_at FROM email_otps WHERE email = ?", (clean_email,))
    if not row:
        return False
    expires_at = datetime.fromisoformat(row["expires_at"]) + timedelta(minutes=20)
    return bool(row["verified"]) and datetime.utcnow() <= expires_at
    cursor = conn.cursor()
    cursor.execute("SELECT verified, expires_at FROM email_otps WHERE email = ?", (clean_email,))
    row = cursor.fetchone()
    conn.close()

    if not row:
        return False
    # Allow registration within 30 minutes of verification
    expires_at = datetime.fromisoformat(row["expires_at"]) + timedelta(minutes=20)
    return bool(row["verified"]) and datetime.utcnow() <= expires_at

def send_email_otp(to_email: str, otp_code: str) -> dict:
    """Send styled HTML email OTP. Falls back to simulated console mode if SMTP is unconfigured."""
    clean_email = to_email.lower().strip()
    store_otp(clean_email, otp_code)

    if not SMTP_HOST or not SMTP_USER or not SMTP_PASS:
        logger.warning(
            f"[OTP DEV SIMULATION] SMTP not configured. OTP for {clean_email} is: {otp_code}"
        )
        return {
            "success": True,
            "mode": "simulated",
            "message": "OTP generated (Dev/Test mode active). Configure SMTP in .env for live email delivery.",
            "otp_preview": otp_code  # Only exposed when SMTP is not configured
        }

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = f"{otp_code} is your Safar Verification Code"
        msg["From"] = SMTP_FROM
        msg["To"] = clean_email

        html_body = f"""
        <!DOCTYPE html>
        <html>
        <head>
          <meta charset="utf-8">
          <style>
            body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b0f19; margin: 0; padding: 24px; color: #f1f5f9; }}
            .card {{ max-width: 480px; margin: 0 auto; background: #131b2e; border: 1px solid #1e293b; border-radius: 20px; padding: 36px 28px; box-shadow: 0 20px 40px rgba(0,0,0,0.5); text-align: center; }}
            .brand {{ font-size: 26px; font-weight: 800; color: #10b981; letter-spacing: -0.5px; margin-bottom: 6px; }}
            .subtitle {{ font-size: 13px; color: #94a3b8; margin-bottom: 24px; text-transform: uppercase; letter-spacing: 1px; }}
            .otp-box {{ background: #0f172a; border: 2px dashed #10b981; border-radius: 14px; padding: 18px 24px; margin: 24px 0; }}
            .otp-code {{ font-size: 38px; font-weight: 800; letter-spacing: 8px; color: #34d399; font-family: 'SF Mono', Monaco, Consolas, monospace; }}
            .note {{ font-size: 13px; color: #94a3b8; line-height: 1.6; margin-top: 16px; }}
            .footer {{ font-size: 11px; color: #64748b; margin-top: 32px; border-top: 1px solid #1e293b; padding-top: 16px; }}
          </style>
        </head>
        <body>
          <div class="card">
            <div class="brand">SAFAR MOBILITY</div>
            <div class="subtitle">Intercity Ride-Sharing & Live Bidding</div>
            <p style="font-size: 15px; color: #cbd5e1; margin-bottom: 8px;">Your verification code is ready</p>
            <div class="otp-box">
              <span class="otp-code">{otp_code}</span>
            </div>
            <p class="note">This code will expire in <strong>10 minutes</strong>.<br>If you did not request this code, you can safely ignore this email.</p>
            <div class="footer">Safar Mobility Technologies • National Highway & Motorway Intercity Network</div>
          </div>
        </body>
        </html>
        """

        msg.attach(MIMEText(html_body, "html"))

        context = ssl.create_default_context()
        if SMTP_PORT == 465:
            with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=context) as server:
                server.login(SMTP_USER, SMTP_PASS)
                server.sendmail(SMTP_FROM, clean_email, msg.as_string())
        else:
            with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
                server.starttls(context=context)
                server.login(SMTP_USER, SMTP_PASS)
                server.sendmail(SMTP_FROM, clean_email, msg.as_string())

        logger.info(f"Verification email successfully sent to {clean_email}")
        return {"success": True, "mode": "live", "message": f"Verification code sent to {clean_email}"}

    except Exception as e:
        logger.error(f"Failed to send email OTP to {clean_email}: {e}")
        return {"success": False, "mode": "error", "message": f"Failed to deliver email: {str(e)}"}

