from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import logging
import os
import sys
from typing import Optional

from catalog_extractor import extract_catalog

# Ensure UTF-8 output on Windows consoles
try:
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

logging.basicConfig(
    level=logging.DEBUG if os.getenv("CERAMIC_AI_DEBUG", "").lower() in {"1", "true", "yes"} else logging.INFO,
    format="%(levelname)s %(name)s %(message)s",
)

VERSION = "6.0.0"

app = FastAPI(title="Ceramic AI Service", version=VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {"success": True, "message": "Ceramic AI Python service is running", "version": VERSION}


@app.get("/health")
def health():
    return {"success": True, "service": "ai-service", "status": "healthy", "version": VERSION}


@app.post("/extract")
def extract_pdf(
    file: UploadFile = File(...),
    original_filename: Optional[str] = Form(None),
):
    filename = os.path.basename(original_filename or file.filename or "document.pdf")
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are allowed")

    pdf_bytes = file.file.read()
    if not pdf_bytes or len(pdf_bytes) < 50:
        raise HTTPException(status_code=400, detail="Uploaded PDF is empty or invalid")
    if b"%PDF-" not in pdf_bytes[:1024]:
        raise HTTPException(status_code=400, detail="Uploaded file does not have a valid PDF signature")

    try:
        result = extract_catalog(pdf_bytes, filename)
    except Exception as error:
        logging.exception("PDF extraction error for %s", filename)
        raise HTTPException(status_code=500, detail=f"PDF extraction failed: {error}")

    products = result["products"]
    print(f"[AI SERVICE] Extracted {len(products)} products from {filename} ({result['pages']} pages)")
    response = {
        "success": bool(products),
        "status": "success" if products else "failed",
        "version": VERSION,
        "filename": filename,
        "pages": result["pages"],
        "totalProducts": len(products),
        "product_count": len(products),
        "products": products,
        "pageWarnings": result["page_warnings"],
        "failed_pages": result["failed_pages"],
    }
    if not products:
        message = "No product labels with reliable names or codes were found in this PDF."
        response.update({"message": message, "errors": [message], "error": message})
    else:
        response["message"] = "PDF processed successfully"
    return response
