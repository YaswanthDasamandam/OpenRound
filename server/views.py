"""HTML views for the OpenRound Hiring Manager Dashboard and Preview pages."""

from __future__ import annotations

import html
import json
from typing import Any


def _status_badge_style(status: str) -> str:
    colors = {
        "draft": ("#e2e8f0", "#334155"),
        "verifying": ("#fef3c7", "#92400e"),
        "queued": ("#fef3c7", "#92400e"),
        "verified": ("#dcfce7", "#166534"),
        "failed": ("#fee2e2", "#991b1b"),
        "locked_published": ("#dbeafe", "#1e40af"),
        "superseded": ("#f1f5f9", "#64748b"),
    }
    bg, fg = colors.get(status, ("#f1f5f9", "#334155"))
    return (
        f"display:inline-block;padding:3px 10px;border-radius:999px;"
        f"font-size:12px;font-weight:600;background:{bg};color:{fg};"
    )


def render_layout(title: str, body_html: str) -> str:
    """Wrap page content in a clean responsive HTML layout."""
    esc_title = html.escape(title)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc_title} — OpenRound</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }}
    header {{ background: #0f172a; color: #f8fafc; padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; }}
    header a {{ color: #f8fafc; text-decoration: none; font-weight: 700; font-size: 18px; }}
    main {{ max-width: 1020px; margin: 28px auto; padding: 0 20px; }}
    .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; margin-bottom: 20px; box-shadow: 0 1px 2px rgba(0,0,0,0.03); }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
    th, td {{ text-align: left; padding: 10px 12px; border-bottom: 1px solid #e2e8f0; font-size: 14px; }}
    th {{ color: #475569; font-weight: 600; background: #f8fafc; }}
    .btn {{ display: inline-block; padding: 8px 14px; border-radius: 6px; border: none; background: #2563eb; color: #fff; font-weight: 600; font-size: 14px; cursor: pointer; text-decoration: none; }}
    .btn-secondary {{ background: #475569; }}
    .btn-lock {{ background: #059669; }}
    input[type="text"], input[type="file"] {{ padding: 7px 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-size: 14px; }}
    pre {{ background: #0f172a; color: #e2e8f0; padding: 14px; border-radius: 8px; overflow-x: auto; font-size: 13px; line-height: 1.45; }}
    .muted {{ color: #64748b; font-size: 13px; }}
    .error-box {{ background: #fef2f2; border: 1px solid #fecaca; color: #991b1b; padding: 12px 14px; border-radius: 8px; margin-bottom: 14px; }}
    .row {{ display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }}
  </style>
</head>
<body>
  <header>
    <a href="/">OpenRound Assessment Studio</a>
    <span class="muted" style="color:#94a3b8;">Local Control Plane</span>
  </header>
  <main>{body_html}</main>
</body>
</html>"""


def render_dashboard(rows: list[dict[str, Any]]) -> str:
    """Render the Hiring Manager dashboard HTML."""
    rows_html = ""
    for r in rows:
        aid = html.escape(r["assessment_id"])
        title = html.escape(r.get("title") or "(Untitled draft)")
        rev = int(r["current_revision"])
        status = str(r["status"])
        updated = html.escape(str(r["updated_at"]))
        badge = f'<span style="{_status_badge_style(status)}">{html.escape(status)}</span>'
        rows_html += (
            f"<tr>"
            f"<td><code>{aid}</code></td>"
            f"<td>{title}</td>"
            f"<td>rev {rev}</td>"
            f"<td>{badge}</td>"
            f"<td class='muted'>{updated}</td>"
            f"<td><a class='btn btn-secondary' href='/assessments/{aid}/preview'>Preview</a></td>"
            f"</tr>"
        )
    if not rows_html:
        rows_html = "<tr><td colspan='6' class='muted'>No assessments yet. Upload a .zip below or push via MCP.</td></tr>"

    body = f"""
    <div class="card">
      <h2 style="margin-top:0;">Upload Assessment Folder (.zip)</h2>
      <p class="muted">Must include <code>openround.json</code>, <code>README.md</code>, <code>evaluation.md</code>, and declared test files (max 50 MB).</p>
      <form method="post" action="/dashboard/upload-zip" enctype="multipart/form-data">
        <div class="row">
          <input type="file" name="archive" accept=".zip" required />
          <input type="text" name="assessment_id" placeholder="Existing assessment_id (optional)" />
          <button type="submit" class="btn">Upload &amp; Verify</button>
        </div>
      </form>
    </div>

    <div class="card">
      <h2 style="margin-top:0;">Assessments</h2>
      <table>
        <thead>
          <tr><th>ID</th><th>Title</th><th>Revision</th><th>Status</th><th>Updated</th><th>Action</th></tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>
    """
    return render_layout("Dashboard", body)


def render_preview_page(assessment_id: str, status_payload: dict[str, Any]) -> str:
    """Render an individual assessment's preview and Final Lock page."""
    status = str(status_payload.get("status") or "draft")
    title = html.escape(status_payload.get("title") or assessment_id)
    aid_esc = html.escape(assessment_id)
    rev = int(status_payload.get("revision") or 0)
    ver_id = html.escape(str(status_payload.get("verification_id") or "—"))
    locked_upload = html.escape(str(status_payload.get("locked_upload_id") or "—"))
    badge = f'<span style="{_status_badge_style(status)}">{html.escape(status)}</span>'

    lock_section = ""
    if status == "verified":
        lock_section = f"""
        <form method="post" action="/dashboard/assessments/{aid_esc}/lock" style="display:inline;">
          <button type="submit" class="btn btn-lock">Final Lock &amp; Publish</button>
        </form>
        """
    elif status == "locked_published":
        lock_section = f"<p><strong>Locked Upload:</strong> <code>{locked_upload}</code></p>"

    reupload_section = ""
    if status != "locked_published":
        reupload_section = f"""
        <div class="card">
          <h3>Upload New .zip Revision</h3>
          <form method="post" action="/dashboard/upload-zip" enctype="multipart/form-data">
            <input type="hidden" name="assessment_id" value="{aid_esc}" />
            <div class="row">
              <input type="file" name="archive" accept=".zip" required />
              <button type="submit" class="btn">Upload &amp; Verify Revision {rev + 1}</button>
            </div>
          </form>
        </div>
        """

    checks = status_payload.get("checks")
    checks_html = (
        f"<pre>{html.escape(json.dumps(checks, indent=2))}</pre>"
        if checks is not None
        else "<p class='muted'>No verification check output yet.</p>"
    )

    errors = status_payload.get("errors") or []
    error_html = ""
    if errors or status_payload.get("failed_gate") or status_payload.get("error_code"):
        err_lines = "".join(f"<li>{html.escape(str(e))}</li>" for e in errors)
        error_html = f"""
        <div class="error-box">
          <strong>Failed Gate:</strong> {html.escape(str(status_payload.get("failed_gate") or "—"))}
          &nbsp;|&nbsp;
          <strong>Error Code:</strong> {html.escape(str(status_payload.get("error_code") or "—"))}
          <ul>{err_lines}</ul>
        </div>
        """

    logs_tail = status_payload.get("logs_tail")
    if not logs_tail:
        logs_html = ""
    elif status in ("verified", "locked_published"):
        logs_html = (
            "<details style='margin-top:12px;'>"
            "<summary style='cursor:pointer;color:#475569;font-weight:600;'>"
            "View raw starter test logs (optional)"
            "</summary>"
            f"<pre>{html.escape(str(logs_tail))}</pre>"
            "</details>"
        )
    else:
        logs_html = f"<h3>Logs Tail</h3><pre>{html.escape(str(logs_tail))}</pre>"

    auto_refresh = (
        "<script>setTimeout(function(){ window.location.reload(); }, 2500);</script>"
        if status in ("verifying", "queued")
        else ""
    )

    body = f"""
    <p><a class="btn btn-secondary" href="/">&larr; All Assessments</a></p>
    <div class="card">
      <div class="row" style="justify-content:space-between;">
        <div>
          <h1 style="margin-bottom:4px;">{title}</h1>
          <div class="muted">ID: <code>{aid_esc}</code> &middot; Revision: <strong>{rev}</strong> &middot; Verification: <code>{ver_id}</code></div>
        </div>
        <div>{badge}</div>
      </div>
      <div style="margin-top:16px;">{lock_section}</div>
    </div>

    <div class="card">
      <h2>Verification Status</h2>
      {error_html}
      <h3>Checks</h3>
      {checks_html}
      {logs_html}
    </div>
    {reupload_section}
    {auto_refresh}
    """
    return render_layout(f"Preview {assessment_id}", body)
