"""
routes/template.py – Template selection and multi-page preview endpoints.

POST /template/select    →  generate full website, set status=Ready
GET  /preview/{id}       →  render preview wrapper page (iframe)
GET  /generated/{id}     →  serve generated index.html (no-cache)
GET  /generated/{id}/{path} → serve any sub-page or asset inside client folder
GET  /download/{id}      →  download generated index.html
"""
import logging
import zipfile
import io
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, FileResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from config import VALID_TEMPLATES, GENERATED_SITES_DIR
from database import get_db
import crud
from engine import inject_variables
from schemas import TemplateSelectRequest, TemplateSelectionOut

router    = APIRouter()
BASE_DIR  = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates" / "ui"))

logger = logging.getLogger("routes.template")

# Common MIME types for serving assets from generated folders
MIME_MAP = {
    ".html": "text/html; charset=utf-8",
    ".css":  "text/css",
    ".js":   "application/javascript",
    ".png":  "image/png",
    ".jpg":  "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif":  "image/gif",
    ".svg":  "image/svg+xml",
    ".ico":  "image/x-icon",
    ".woff": "font/woff",
    ".woff2":"font/woff2",
    ".ttf":  "font/ttf",
}


# ── POST /template/select ─────────────────────────────────────────────────────

@router.post("/template/select", response_model=TemplateSelectionOut, tags=["Template"])
def select_template(data: TemplateSelectRequest, db: Session = Depends(get_db)):
    """
    Accept {client_id, template_name}, run the full generation pipeline,
    and advance the client status through the lifecycle:

      Processing → Generated → Validated → Ready   (on success)
      Processing → Failed                           (on error)
    """
    logger.info("SELECT  client_id=%s  template=%s", data.client_id, data.template_name)

    client = crud.get_client(db, data.client_id)
    if not client:
        raise HTTPException(status_code=404, detail=f"Client {data.client_id} not found")

    if data.template_name not in VALID_TEMPLATES:
        raise HTTPException(
            status_code=400,
            detail=f"template_name must be one of: {sorted(VALID_TEMPLATES)}"
        )

    logger.info("Client data: title=%r | contact=%r | address=%r | email=%r | location=%r",
                client.title, client.contact, client.address,
                client.email, client.location)

    # ── Status: Processing ────────────────────────────────────────────────
    crud.update_client_status(db, data.client_id, "Processing")

    client_data = {
        "title":     client.title,
        "contact":   client.contact,
        "email":     client.email     or "",
        "address":   client.address,
        "location":  client.location  or "",
        "details":   client.details,
        "logo_text": client.logo_text or client.title,
    }

    try:
        # ── Status: Generated (clone + injection done) ────────────────────
        generated_path = inject_variables(
            client_id=data.client_id,
            template_name=data.template_name,
            client_data=client_data,
        )
        crud.update_client_status(db, data.client_id, "Generated")
        logger.info("Generated path: %s", generated_path)

        # ── Status: Validated ─────────────────────────────────────────────
        # Validation already runs inside inject_variables (validator.py).
        # We promote to Validated here after a successful return.
        crud.update_client_status(db, data.client_id, "Validated")

    except (FileNotFoundError, ValueError) as exc:
        logger.error("Generation failed: %s", exc)
        crud.update_client_status(db, data.client_id, "Failed")
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:
        logger.error("Unexpected generation error: %s", exc)
        crud.update_client_status(db, data.client_id, "Failed")
        raise HTTPException(status_code=500, detail=f"Generation error: {exc}")

    selection = crud.create_template_selection(
        db,
        client_id=data.client_id,
        template_name=data.template_name,
        generated_path=generated_path,
    )

    # ── Status: Ready ─────────────────────────────────────────────────────
    crud.update_client_status(db, data.client_id, "Ready")
    logger.info("Selection saved id=%s | status=Ready", selection.id)
    return selection



# ── GET /preview/{client_id} ──────────────────────────────────────────────────

@router.get("/preview/{client_id}", response_class=HTMLResponse, tags=["Preview"])
def preview_page(client_id: int, request: Request, db: Session = Depends(get_db)):
    """Render the preview wrapper page; iframe loads /generated/{id}."""
    client    = crud.get_client(db, client_id)
    selection = crud.get_template_selection(db, client_id)

    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    if not selection or not selection.generated_path:
        raise HTTPException(status_code=404,
                            detail="No website generated yet. Please select a template first.")

    generated_index = Path(selection.generated_path)
    if not generated_index.exists():
        raise HTTPException(status_code=500, detail="Generated file missing from disk.")

    response = templates.TemplateResponse("preview.html", {
        "request":       request,
        "client":        client,
        "template_name": selection.template_name,
        # Cache-buster: unique per selection
        "preview_src":   f"/generated/{client_id}?v={selection.id}",
    })
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


# ── GET /generated/{client_id} ────────────────────────────────────────────────

@router.get("/generated/{client_id}", response_class=HTMLResponse, tags=["Preview"])
def serve_generated_index(client_id: int, db: Session = Depends(get_db)):
    """
    Serve the generated index.html inside the iframe.
    Uses a base-href so relative links to CSS / JS / other pages resolve correctly.
    """
    selection = crud.get_template_selection(db, client_id)
    if not selection or not selection.generated_path:
        raise HTTPException(status_code=404, detail="Generated page not found")

    generated_index = Path(selection.generated_path)
    if not generated_index.exists():
        raise HTTPException(status_code=500, detail="File missing on disk")

    html = generated_index.read_text(encoding="utf-8")

    # Inject a <base href> so all relative asset links resolve to the client's folder.
    # This is the key to making CSS/JS/images load correctly from an iframe.
    base_tag = f'<base href="/site/{client_id}/">'
    if "<head>" in html:
        html = html.replace("<head>", f"<head>\n    {base_tag}", 1)
    elif "<HEAD>" in html:
        html = html.replace("<HEAD>", f"<HEAD>\n    {base_tag}", 1)

    return HTMLResponse(
        content=html,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma":        "no-cache",
        }
    )


# ── GET /site/{client_id}/{path} ──────────────────────────────────────────────

@router.get("/site/{client_id}/{file_path:path}", tags=["Preview"])
def serve_generated_asset(client_id: int, file_path: str):
    """
    Serve any file (CSS, JS, image, sub-page HTML) from the client's generated folder.
    This enables the base-href approach to work: the iframe can load all assets.
    """
    client_dir  = GENERATED_SITES_DIR / f"client_{client_id}"
    target_file = client_dir / file_path

    # Security: prevent directory traversal
    if not str(target_file.resolve()).startswith(str(client_dir.resolve())):
        raise HTTPException(status_code=403, detail="Access denied")

    if not target_file.exists() or not target_file.is_file():
        raise HTTPException(status_code=404, detail=f"Asset not found: {file_path}")

    suffix   = target_file.suffix.lower()
    media    = MIME_MAP.get(suffix, "application/octet-stream")
    no_cache = {"Cache-Control": "no-store, no-cache, must-revalidate"}

    if suffix == ".html":
        # Inject base href into sub-pages too so their relative links resolve
        html = target_file.read_text(encoding="utf-8")
        base_tag = f'<base href="/site/{client_id}/">'
        if "<head>" in html:
            html = html.replace("<head>", f"<head>\n    {base_tag}", 1)
        elif "<HEAD>" in html:
            html = html.replace("<HEAD>", f"<HEAD>\n    {base_tag}", 1)
        return HTMLResponse(content=html, headers=no_cache)

    return FileResponse(path=str(target_file), media_type=media)


# ── GET /download/{client_id} ─────────────────────────────────────────────────

@router.get("/download/{client_id}", tags=["Preview"])
def download_generated(client_id: int, db: Session = Depends(get_db)):
    """
    Download the entire generated website as a ZIP file.
    The ZIP contains all pages, CSS, JS and images ready to deploy anywhere.
    """
    selection = crud.get_template_selection(db, client_id)
    if not selection or not selection.generated_path:
        raise HTTPException(status_code=404, detail="Generated page not found")

    client_dir = GENERATED_SITES_DIR / f"client_{client_id}"
    if not client_dir.exists():
        raise HTTPException(status_code=500, detail="Generated folder missing on disk")

    # Build ZIP in memory
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path in client_dir.rglob("*"):
            if file_path.is_file():
                arcname = file_path.relative_to(client_dir)
                zf.write(file_path, arcname)

    zip_buffer.seek(0)
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f"attachment; filename=website_client_{client_id}.zip"
        }
    )
