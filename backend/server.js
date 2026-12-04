const express = require("express");
const cors = require("cors");
const multer = require("multer");
const path = require("path");
const fs = require("fs");
const axios = require("axios");
const FormData = require("form-data");
const crypto = require("crypto");

const app = express();
const productsFilePath = process.env.PRODUCTS_FILE_PATH
  ? path.resolve(process.env.PRODUCTS_FILE_PATH)
  : path.join(__dirname, "data", "products.json");
const aiServiceUrl = process.env.AI_SERVICE_URL || "http://127.0.0.1:8000";
const extractionBatches = new Map();
const extractionCache = new Map();

function loadExtractedProducts() {
  try {
    const products = JSON.parse(fs.readFileSync(productsFilePath, "utf8"));
    if (!Array.isArray(products)) {
      throw new Error("Product store must contain a JSON array");
    }
    return products;
  } catch (error) {
    if (error.code === "ENOENT") {
      return [];
    }
    throw error;
  }
}

function persistExtractedProducts(products) {
  fs.mkdirSync(path.dirname(productsFilePath), { recursive: true });
  const temporaryPath = `${productsFilePath}.${process.pid}.tmp`;
  fs.writeFileSync(temporaryPath, `${JSON.stringify(products, null, 2)}\n`, "utf8");
  fs.renameSync(temporaryPath, productsFilePath);
}

function productIdentity(product) {
  const identityFields = [
    product.sourceFile || product.source_pdf,
    product.sku || product.productCode,
    product.product_name || product.productName,
    product.category,
    product.collection,
    product.application,
    product.size,
    product.actual_size,
    product.surface,
    product.finish,
    product.texture,
    product.colour || product.color,
  ];

  return JSON.stringify(identityFields.map((value) => {
    if (Array.isArray(value)) {
      return value.map((item) => String(item ?? "").trim().toLowerCase()).sort();
    }
    return String(value ?? "").trim().toLowerCase();
  }));
}

function exactCatalogIdentity(product) {
  const sku = String(product.sku || product.productCode || "").trim().toLowerCase();
  const name = String(product.product_name || product.productName || "").trim().toLowerCase();
  const collection = String(product.collection || "").trim().toLowerCase();
  const size = String(product.size || "").trim().toLowerCase();
  if (sku) {
    return JSON.stringify(["sku", sku, collection, size, name]);
  }
  if (name && size && collection) {
    return JSON.stringify(["named", name, collection, size]);
  }
  return null;
}

function annotateCrossCatalogSources(products) {
  const groups = new Map();
  for (const product of products) {
    const identity = exactCatalogIdentity(product);
    if (!identity) {
      continue;
    }
    if (!groups.has(identity)) {
      groups.set(identity, []);
    }
    groups.get(identity).push(product);
  }
  for (const group of groups.values()) {
    const sources = [];
    const seen = new Set();
    for (const product of group) {
      for (const source of product.source_files || [{
        pdf: product.sourceFile || product.source_pdf,
        page: product.sourcePage ?? product.source_page,
      }]) {
        if (!source?.pdf || source.page == null) {
          continue;
        }
        const key = `${String(source.pdf).toLowerCase()}::${Number(source.page)}`;
        if (seen.has(key)) {
          continue;
        }
        seen.add(key);
        sources.push({ pdf: source.pdf, page: Number(source.page) });
      }
    }
    if (sources.length > 1) {
      for (const product of group) {
        product.source_files = sources;
      }
    }
  }
  return products;
}

function mergeExtractedProducts(existingProducts, incomingProducts) {
  const mergedProducts = [...existingProducts];
  const productIndexes = new Map(
    mergedProducts.map((product, index) => [productIdentity(product), index])
  );

  for (const product of incomingProducts) {
    const identity = productIdentity(product);
    const existingIndex = productIndexes.get(identity);

    if (existingIndex === undefined) {
      productIndexes.set(identity, mergedProducts.length);
      mergedProducts.push(product);
      continue;
    }

    const existingProduct = mergedProducts[existingIndex];
    const pages = [...new Set([
      ...(existingProduct.pages || []),
      existingProduct.sourcePage ?? existingProduct.source_page,
      ...(product.pages || []),
      product.sourcePage ?? product.source_page,
    ].filter((page) => page !== null && page !== undefined).map(Number).filter(Number.isInteger))].sort((a, b) => a - b);
    const sourceFiles = [];
    const seenSources = new Set();
    for (const source of [
      ...(existingProduct.source_files || []),
      ...(product.source_files || []),
      {
        pdf: existingProduct.sourceFile || existingProduct.source_pdf,
        page: existingProduct.sourcePage ?? existingProduct.source_page,
      },
      {
        pdf: product.sourceFile || product.source_pdf,
        page: product.sourcePage ?? product.source_page,
      },
    ]) {
      if (!source?.pdf || source.page === null || source.page === undefined) {
        continue;
      }
      const key = `${String(source.pdf).toLowerCase()}::${Number(source.page)}`;
      if (seenSources.has(key)) {
        continue;
      }
      seenSources.add(key);
      sourceFiles.push({ pdf: source.pdf, page: Number(source.page) });
    }
    mergedProducts[existingIndex] = {
      ...existingProduct,
      ...product,
      sourcePage: existingProduct.sourcePage ?? existingProduct.source_page ?? product.sourcePage ?? product.source_page ?? pages[0] ?? null,
      source_page: existingProduct.source_page ?? existingProduct.sourcePage ?? product.source_page ?? product.sourcePage ?? pages[0] ?? null,
      pages,
      source_files: sourceFiles,
      image: product.image || product.product_image || existingProduct.image || existingProduct.product_image || null,
      product_image: product.product_image || product.image || existingProduct.product_image || existingProduct.image || null,
      imageReason: (product.image || product.product_image)
        ? product.imageReason ?? null
        : (existingProduct.image || existingProduct.product_image)
          ? existingProduct.imageReason ?? null
          : product.imageReason || existingProduct.imageReason || null,
    };
  }

  return mergedProducts;
}

function productImagePaths(products) {
  const paths = new Set();
  for (const product of products) {
    for (const image of [
      product.image,
      product.product_image,
      ...(Array.isArray(product.additional_images) ? product.additional_images : []),
    ]) {
      if (image) {
        paths.add(String(image));
      }
    }
  }
  return paths;
}

function isFromSourceFile(product, fileName) {
  return String(product.sourceFile || product.source_pdf || "").trim().toLowerCase()
    === String(fileName || "").trim().toLowerCase();
}

// Deletes extracted image files that no remaining product references.
function deleteUnreferencedImages(candidatePaths, remainingProducts) {
  const stillUsed = productImagePaths(remainingProducts);
  const extractedRoot = path.resolve(extractedImagesDir);
  let deleted = 0;
  for (const imagePath of candidatePaths) {
    if (stillUsed.has(imagePath)) {
      continue;
    }
    const absoluteImagePath = path.resolve(__dirname, "..", "ai-service", imagePath);
    if (!absoluteImagePath.startsWith(`${extractedRoot}${path.sep}`) || !fs.existsSync(absoluteImagePath)) {
      continue;
    }
    try {
      fs.unlinkSync(absoluteImagePath);
      deleted++;
    } catch (imageError) {
      console.warn(`⚠️ Could not delete image ${imagePath}:`, imageError.message);
    }
  }
  return deleted;
}

// A re-extracted PDF replaces that PDF's previous products (and their images)
// instead of being merged with them, so stale or wrong records do not survive.
function replaceCatalogProducts(existingProducts, fileName, incomingProducts) {
  const previous = existingProducts.filter((product) => isFromSourceFile(product, fileName));
  const remaining = existingProducts.filter((product) => !isFromSourceFile(product, fileName));
  const updated = annotateCrossCatalogSources(
    mergeExtractedProducts(remaining, mergeExtractedProducts([], incomingProducts))
  );
  deleteUnreferencedImages(productImagePaths(previous), updated);
  return updated;
}

let extractedProducts = loadExtractedProducts();

app.use(cors());
app.use(express.json());

// =====================================================
// Static Files: Extracted Images
// =====================================================

const extractedImagesDir = path.join(
  __dirname,
  "..",
  "ai-service",
  "extracted_images"
);

if (!fs.existsSync(extractedImagesDir)) {
  fs.mkdirSync(extractedImagesDir, { recursive: true });
}

app.use(
  "/extracted_images",
  express.static(extractedImagesDir)
);

// =====================================================
// Upload Folder Configuration
// =====================================================

const uploadDir = process.env.PDF_UPLOAD_DIR
  ? path.resolve(process.env.PDF_UPLOAD_DIR)
  : path.join(__dirname, "upload");

if (!fs.existsSync(uploadDir)) {
  fs.mkdirSync(uploadDir, { recursive: true });
}

const storage = multer.diskStorage({
  destination: (req, file, cb) => {
    cb(null, uploadDir);
  },
  filename: (req, file, cb) => {
    const safeName = file.originalname.replace(/[^a-zA-Z0-9.-]/g, "_");
    const uniqueName = `${Date.now()}-${crypto.randomUUID()}-${safeName}`;
    cb(null, uniqueName);
  },
});

const upload = multer({
  storage,
  limits: {
    files: 50,
    fileSize: 100 * 1024 * 1024, // 100 MB max per file
  },
  fileFilter: (req, file, cb) => {
    if (file.mimetype === "application/pdf" || file.originalname.toLowerCase().endsWith(".pdf")) {
      cb(null, true);
    } else {
      cb(new Error("Only PDF files are allowed"));
    }
  },
});

// =====================================================
// Node → Python PDF Extraction Helper
// =====================================================

async function processPdfWithPython(file) {
  const filename = path.basename(file.filename || "");
  const fileName = file.fileName || filename;
  const filePath = path.join(uploadDir, filename);

  if (!filename || !filename.toLowerCase().endsWith(".pdf") || !fs.existsSync(filePath)) {
    return {
      success: false,
      filename: filename,
      fileName,
      status: "failed",
      products: [],
      productCount: 0,
      product_count: 0,
      errors: ["File not found on server"],
      error: "File not found on server",
      failed_pages: [],
    };
  }

  try {
    const fileBuffer = fs.readFileSync(filePath);
    const contentHash = crypto.createHash("sha256").update(fileBuffer).digest("hex");
    const cacheKey = JSON.stringify([contentHash, fileName.toLowerCase()]);
    const cachedResult = extractionCache.get(cacheKey);
    if (cachedResult && cachedResult.products.every((product) => !product.image || fs.existsSync(path.resolve(__dirname, "..", "ai-service", product.image)))) {
      extractionCache.delete(cacheKey);
      extractionCache.set(cacheKey, cachedResult);
      const products = cachedResult.products.map((product) => ({ ...product, sourceFile: fileName }));
      return {
        success: true,
        filename,
        fileName,
        status: "success",
        products,
        productCount: products.length,
        product_count: products.length,
        errors: [],
        pageWarnings: cachedResult.pageWarnings,
        failed_pages: cachedResult.failedPages || [],
        cached: true,
      };
    }

    const form = new FormData();

    form.append("file", fileBuffer, {
      filename: fileName || filename,
      contentType: "application/pdf",
    });
    form.append("original_filename", fileName || filename);

    console.log(`➡️ [AI Service] Forwarding PDF: ${filename} (${(fileBuffer.length / 1024 / 1024).toFixed(2)} MB)`);

    const response = await axios.post(
      `${aiServiceUrl}/extract`,
      form,
      {
        headers: {
          ...form.getHeaders(),
        },
        maxContentLength: Infinity,
        maxBodyLength: Infinity,
        // Image-only catalogs are OCR'd page by page and can take a few minutes.
        timeout: Number(process.env.AI_EXTRACT_TIMEOUT_MS) || 900000,
      }
    );

    console.log(`✅ [AI Service] Extraction completed for: ${filename} (${response.data.totalProducts || 0} products)`);

    const products = Array.isArray(response.data?.products)
      ? response.data.products.map((product) => {
          const sourcePage = product.source_page ?? product.sourcePage ?? product.pages?.[0] ?? null;
          const image = product.product_image ?? product.image ?? null;
          return {
            product_name: product.product_name ?? product.productName ?? null,
            productName: product.product_name ?? product.productName ?? null,
            sku: product.sku ?? product.productCode ?? null,
            productCode: product.sku ?? product.productCode ?? null,
            collection: product.collection ?? null,
            category: product.category ?? null,
            application: product.application ?? null,
            size: product.size ?? null,
            actual_size: product.actual_size ?? null,
            finish: product.finish ?? null,
            surface: product.surface ?? null,
            texture: product.texture ?? null,
            colour: product.colour ?? product.color ?? null,
            color: product.colour ?? product.color ?? null,
            design: product.design ?? null,
            series: product.series ?? null,
            thickness: product.thickness ?? null,
            water_absorption: product.water_absorption ?? null,
            price: product.price ?? null,
            product_image: image,
            image,
            additional_images: Array.isArray(product.additional_images) ? product.additional_images : [],
            imageReason: product.imageReason ?? null,
            source_pdf: fileName,
            sourceFile: fileName,
            source_page: sourcePage,
            sourcePage,
            pages: Array.isArray(product.pages) ? product.pages : (sourcePage != null ? [sourcePage] : []),
            source_files: Array.isArray(product.source_files) && product.source_files.length
              ? product.source_files
              : [{ pdf: fileName, page: sourcePage }],
            confidence: product.confidence ?? null,
            extraction_method: product.extraction_method ?? null,
            image_extraction_method: product.image_extraction_method ?? null,
            low_confidence: Boolean(product.low_confidence),
          };
        })
      : [];
    const pageWarnings = Array.isArray(response.data?.pageWarnings) ? response.data.pageWarnings : [];
    const failedPages = Array.isArray(response.data?.failed_pages) ? response.data.failed_pages : [];
    if (response.data?.success === false || products.length === 0) {
      return {
        success: false,
        filename,
        fileName,
        status: "failed",
        products: [],
        productCount: 0,
        product_count: 0,
        errors: Array.isArray(response.data?.errors) && response.data.errors.length
          ? response.data.errors
          : [response.data?.error || response.data?.message || "No reliable product records were extracted."],
        error: response.data?.error || response.data?.message || "No reliable product records were extracted.",
        pageWarnings,
        failed_pages: failedPages,
      };
    }
    extractionCache.set(cacheKey, { products, pageWarnings, failedPages });
    if (extractionCache.size > 50) {
      extractionCache.delete(extractionCache.keys().next().value);
    }

    return {
      success: true,
      filename,
      fileName,
      status: "success",
      products,
      productCount: products.length,
      product_count: products.length,
      errors: [],
      pageWarnings,
      failed_pages: failedPages,
      cached: false,
    };

  } catch (error) {
    console.error(
      `❌ [AI Service] Extraction failed for ${filename}:`,
      error.response?.data?.detail || error.message
    );

    return {
      success: false,
      filename: filename,
      fileName,
      status: "failed",
      products: [],
      productCount: 0,
      product_count: 0,
      errors: [
        error.response?.data?.detail ||
        error.message ||
        "AI service processing error",
      ],
      error: error.response?.data?.detail || error.message || "AI service processing error",
      failed_pages: [],
    };
  }
}

// =====================================================
// ROOT & HEALTH ENDPOINTS
// =====================================================

app.get("/", (req, res) => {
  res.json({
    success: true,
    message: "Ceramic AI Backend is running",
    version: "2.0.0",
  });
});

app.get("/api/ai-test", async (req, res) => {
  try {
    const response = await axios.get(`${aiServiceUrl}/health`, { timeout: 5000 });
    return res.json({
      success: true,
      message: "Node.js connected to Python AI service successfully",
      python: response.data,
    });
  } catch (error) {
    return res.status(500).json({
      success: false,
      message: "Could not connect to Python AI service",
      error: error.message,
    });
  }
});

// =====================================================
// PDF UPLOAD API (Fast, reliable Multer ingestion)
// =====================================================

app.post(
  "/api/upload",
  upload.array("pdfs", 50),
  async (req, res) => {
    try {
      if (!req.files || req.files.length === 0) {
        return res.status(400).json({
          success: false,
          message: "No PDF files uploaded",
        });
      }

      const uploadedFiles = req.files.map((file) => ({
        originalName: file.originalname,
        filename: file.filename,
        path: file.path,
        size: file.size,
      }));

      console.log(`📥 Uploaded ${uploadedFiles.length} file(s) successfully.`);

      return res.json({
        success: true,
        message: `${uploadedFiles.length} PDF(s) uploaded successfully`,
        totalFiles: uploadedFiles.length,
        files: uploadedFiles,
      });

    } catch (error) {
      console.error("PDF upload error:", error);
      return res.status(500).json({
        success: false,
        message: "PDF upload failed",
        error: error.message,
      });
    }
  }
);

// =====================================================
// MULTI-PDF AI EXTRACTION API
// =====================================================

app.get("/api/ai-extract/:batchId/status", (req, res) => {
  const batch = extractionBatches.get(req.params.batchId);
  if (!batch) {
    return res.status(404).json({ success: false, message: "Extraction batch not found" });
  }
  return res.json({ success: true, status: batch.status, files: batch.files });
});

app.post("/api/ai-extract", async (req, res) => {
  let batchId;
  let batch;
  try {
    const requestedFiles = Array.isArray(req.body?.files)
      ? req.body.files
      : Array.isArray(req.body?.filenames)
        ? req.body.filenames.map((filename) => ({ filename }))
        : fs.readdirSync(uploadDir)
          .filter((filename) => filename.toLowerCase().endsWith(".pdf"))
          .map((filename) => ({ filename }));
    const filesToProcess = requestedFiles.map((file) => {
      const filename = typeof file === "string" ? file : String(file?.filename || "");
      const fileName = typeof file === "object" && file?.fileName
        ? String(file.fileName)
        : filename;
      return {
        filename,
        fileName,
        invalid: !filename || path.basename(filename) !== filename || !filename.toLowerCase().endsWith(".pdf"),
      };
    });

    if (filesToProcess.length === 0) {
      return res.status(404).json({
        success: false,
        message: "No PDF files found to process",
      });
    }

    console.log(`📚 Starting AI extraction on ${filesToProcess.length} PDF file(s)...`);
    batchId = String(req.body?.batchId || crypto.randomUUID()).slice(0, 120);
    batch = {
      status: "processing",
      files: filesToProcess.map((file) => ({
        filename: file.filename,
        fileName: file.fileName,
        status: "queued",
        productCount: 0,
        errors: [],
      })),
    };
    extractionBatches.set(batchId, batch);

    // OCR is CPU-bound; one active PDF avoids competing Tesseract workers.
    const results = new Array(filesToProcess.length);
    let nextIndex = 0;
    const processNextFile = async () => {
      while (nextIndex < filesToProcess.length) {
        const index = nextIndex++;
        const file = filesToProcess[index];
        batch.files[index] = { ...batch.files[index], status: "processing" };

        let result;
        if (file.invalid) {
          result = {
            success: false,
            filename: file.filename,
            fileName: file.fileName,
            status: "error",
            products: [],
            productCount: 0,
            errors: ["Invalid uploaded PDF identifier"],
          };
        } else {
          console.log(`🚀 [${index + 1}/${filesToProcess.length}] Processing: ${file.filename}`);
          result = await processPdfWithPython(file);
        }

        results[index] = result;
        batch.files[index] = {
          filename: result.filename,
          fileName: result.fileName,
          status: result.status,
          productCount: result.productCount,
          product_count: result.product_count || result.productCount,
          errors: result.errors,
          error: result.error,
          pageWarnings: result.pageWarnings || [],
          failed_pages: result.failed_pages || [],
          cached: result.cached,
        };
      }
    };
    await Promise.all(Array.from({ length: Math.min(1, filesToProcess.length) }, processNextFile));

    const combinedProducts = results.flatMap((result) => result.success ? result.products : []);

    if (combinedProducts.length > 0) {
      let updatedProducts = extractedProducts;
      for (const result of results) {
        if (result.success && result.products.length > 0) {
          updatedProducts = replaceCatalogProducts(updatedProducts, result.fileName, result.products);
        }
      }
      persistExtractedProducts(updatedProducts);
      extractedProducts = updatedProducts;
    }

    const successfulCount = results.filter((r) => r.success).length;
    const failedCount = results.filter((r) => !r.success).length;
    batch.status = "completed";
    setTimeout(() => extractionBatches.delete(batchId), 30 * 60 * 1000).unref();

    console.log(`Extraction finished: ${successfulCount} succeeded, ${failedCount} failed. Total products: ${combinedProducts.length}`);

    return res.json({
      success: true,
      batchId,
      message: "AI extraction completed",
      totalFiles: results.length,
      successfulFiles: successfulCount,
      failedFiles: failedCount,
      totalProducts: combinedProducts.length,
      total_products: combinedProducts.length,
      products: combinedProducts,
      files: results.map((result) => ({
        filename: result.fileName || result.filename,
        status: result.status,
        product_count: result.product_count || result.productCount || 0,
        productCount: result.productCount || 0,
        products: result.products || [],
        failed_pages: result.failed_pages || [],
        pageWarnings: result.pageWarnings || [],
        error: result.error || (result.errors || [])[0] || null,
        errors: result.errors || [],
      })),
    });

  } catch (error) {
    console.error("❌ AI extraction endpoint error:", error.message);
    if (batch) {
      batch.status = "completed";
      batch.error = error.message;
      batch.files = batch.files.map((file) => file.status === "success" || file.status === "error"
        ? file
        : { ...file, status: "error", errors: [error.message] });
      if (batchId) {
        setTimeout(() => extractionBatches.delete(batchId), 30 * 60 * 1000).unref();
      }
    }
    return res.status(500).json({
      success: false,
      message: "AI extraction failed",
      error: error.message,
    });
  }
});

// =====================================================
// SINGLE-FILE AI EXTRACTION API
// =====================================================

app.post("/api/ai-extract-one", async (req, res) => {
  try {
    const file = req.body?.file;

    if (!file || !file.filename) {
      return res.status(400).json({
        success: false,
        message: "No file provided",
      });
    }

    const filename = String(file.filename || "");
    const fileName = String(file.fileName || file.filename || "");

    // Security validation
    if (
      !filename ||
      path.basename(filename) !== filename ||
      !filename.toLowerCase().endsWith(".pdf")
    ) {
      return res.status(400).json({
        success: false,
        message: "Invalid PDF identifier",
      });
    }

    console.log(`🚀 Single-file extraction: ${filename}`);

    // Process only ONE PDF
    const result = await processPdfWithPython({
      filename,
      fileName,
    });

    // Save this PDF's products immediately
    if (result.success && result.products.length > 0) {
      const updatedProducts = replaceCatalogProducts(extractedProducts, fileName, result.products);
      persistExtractedProducts(updatedProducts);
      extractedProducts = updatedProducts;
    }

    console.log(
      result.success
        ? `✅ Single-file extraction completed: ${fileName} (${result.productCount} products)`
        : `❌ Single-file extraction failed: ${fileName}`
    );

    return res.json({
      success: result.success,
      filename,
      fileName,
      status: result.status,
      productCount: result.productCount,
      product_count: result.product_count,
      products: result.products,
      errors: result.errors,
      error: result.error,
      pageWarnings: result.pageWarnings || [],
      failed_pages: result.failed_pages || [],
      cached: result.cached || false,
    });

  } catch (error) {
    console.error(
      "❌ Single-file extraction error:",
      error.message
    );

    return res.status(500).json({
      success: false,
      message: "Single-file extraction failed",
      error: error.message,
    });
  }
});

// =====================================================
// GET EXTRACTED PRODUCTS API
// =====================================================

app.get("/api/products", (req, res) => {
  try {
    return res.json({
      success: true,
      totalProducts: extractedProducts.length,
      products: extractedProducts,
    });
  } catch (error) {
    console.error("Products API error:", error);
    return res.status(500).json({
      success: false,
      message: "Failed to get products",
      error: error.message,
    });
  }
});

// =====================================================
// CLEAR UPLOADED PDFS API
// =====================================================
// =====================================================
// DELETE SINGLE PDF + ITS EXTRACTED PRODUCTS
// =====================================================

// =====================================================
// DELETE SINGLE PDF + ITS PRODUCTS + EXTRACTED IMAGES
// =====================================================

// =====================================================
// DELETE SINGLE PDF + ITS PRODUCTS + EXTRACTED IMAGES
// =====================================================

app.delete("/api/delete-pdf", (req, res) => {
  try {
    const fileName = String(req.body?.fileName || "").trim();

    // -------------------------------------------------
    // 1. Validate original PDF filename
    // -------------------------------------------------
    if (
      !fileName ||
      path.basename(fileName) !== fileName ||
      !fileName.toLowerCase().endsWith(".pdf")
    ) {
      return res.status(400).json({
        success: false,
        message: "Invalid original PDF filename",
      });
    }

    const normalizedSourceFile = fileName.toLowerCase();

    console.log(`🗑️ Deleting single PDF catalog: ${fileName}`);

    // -------------------------------------------------
    // 2. Find products belonging ONLY to this PDF
    // -------------------------------------------------
    const productsToDelete = extractedProducts.filter((product) => {
      const sourcePdf = String(
        product.sourceFile ||
          product.source_pdf ||
          ""
      )
        .trim()
        .toLowerCase();

      return sourcePdf === normalizedSourceFile;
    });

    // -------------------------------------------------
    // 3. Collect images belonging to this PDF
    // -------------------------------------------------
    const imagePaths = new Set();

    for (const product of productsToDelete) {
      const images = [
        product.image,
        product.product_image,
        ...(Array.isArray(product.additional_images)
          ? product.additional_images
          : []),
      ];

      for (const image of images) {
        if (image) {
          imagePaths.add(String(image));
        }
      }
    }

    // -------------------------------------------------
    // 4. Find uploaded physical PDF(s)
    //
    // Uploaded files are stored like:
    // timestamp-uuid-original-name.pdf
    // -------------------------------------------------
    const safeOriginalName = fileName.replace(
      /[^a-zA-Z0-9.-]/g,
      "_"
    );

    const uploadedPdfFiles = fs
      .readdirSync(uploadDir)
      .filter((storedFile) => {
        return (
          storedFile.toLowerCase().endsWith(".pdf") &&
          storedFile.endsWith(`-${safeOriginalName}`)
        );
      });

    // -------------------------------------------------
    // 5. Delete physical uploaded PDF(s)
    // -------------------------------------------------
    let deletedPdfCount = 0;

    for (const storedFile of uploadedPdfFiles) {
      const pdfPath = path.join(uploadDir, storedFile);

      if (fs.existsSync(pdfPath)) {
        try {
          fs.unlinkSync(pdfPath);
          deletedPdfCount++;
        } catch (pdfError) {
          console.warn(
            `⚠️ Could not delete uploaded PDF ${storedFile}:`,
            pdfError.message
          );
        }
      }
    }

    // -------------------------------------------------
    // 6. Remove ONLY this PDF's products
    // -------------------------------------------------
    const remainingProducts = extractedProducts.filter((product) => {
      const sourcePdf = String(
        product.sourceFile ||
          product.source_pdf ||
          ""
      )
        .trim()
        .toLowerCase();

      return sourcePdf !== normalizedSourceFile;
    });

    const deletedProducts =
      extractedProducts.length -
      remainingProducts.length;

    // -------------------------------------------------
    // 7. Find images still used by remaining products
    // -------------------------------------------------
    const remainingImagePaths = new Set();

    for (const product of remainingProducts) {
      const images = [
        product.image,
        product.product_image,
        ...(Array.isArray(product.additional_images)
          ? product.additional_images
          : []),
      ];

      for (const image of images) {
        if (image) {
          remainingImagePaths.add(String(image));
        }
      }
    }

    // -------------------------------------------------
    // 8. Delete images no longer used
    // -------------------------------------------------
    let deletedImages = 0;

    for (const imagePath of imagePaths) {
      // Do not delete an image if another product still uses it.
      if (remainingImagePaths.has(imagePath)) {
        continue;
      }

      const absoluteImagePath = path.resolve(
        __dirname,
        "..",
        "ai-service",
        imagePath
      );

      const extractedRoot =
        path.resolve(extractedImagesDir);

      // Security: only delete inside extracted_images
      if (
        absoluteImagePath.startsWith(
          `${extractedRoot}${path.sep}`
        ) &&
        fs.existsSync(absoluteImagePath)
      ) {
        try {
          fs.unlinkSync(absoluteImagePath);
          deletedImages++;
        } catch (imageError) {
          console.warn(
            `⚠️ Could not delete image ${imagePath}:`,
            imageError.message
          );
        }
      }
    }

    // -------------------------------------------------
    // 9. Recalculate cross-catalog source information
    // -------------------------------------------------
    const updatedProducts =
      annotateCrossCatalogSources(
        remainingProducts
      );

    // -------------------------------------------------
    // 10. Save remaining products
    // -------------------------------------------------
    persistExtractedProducts(
      updatedProducts
    );

    extractedProducts =
      updatedProducts;

    // -------------------------------------------------
    // 11. Clear extraction cache for this PDF
    // -------------------------------------------------
    for (
      const [cacheKey, cachedResult]
      of extractionCache.entries()
    ) {
      const cachedProducts =
        Array.isArray(
          cachedResult?.products
        )
          ? cachedResult.products
          : [];

      const belongsToDeletedPdf =
        cachedProducts.some((product) => {
          const sourcePdf = String(
            product.sourceFile ||
              product.source_pdf ||
              ""
          )
            .trim()
            .toLowerCase();

          return (
            sourcePdf ===
            normalizedSourceFile
          );
        });

      if (belongsToDeletedPdf) {
        extractionCache.delete(
          cacheKey
        );
      }
    }

    console.log(
      `✅ Deleted ${fileName}: ${deletedProducts} products, ${deletedImages} images, ${deletedPdfCount} uploaded PDF(s)`
    );

    // -------------------------------------------------
    // 12. Response
    // -------------------------------------------------
    return res.json({
      success: true,
      message:
        "PDF and its extracted data deleted successfully",

      fileName,

      deletedPdf:
        deletedPdfCount > 0,

      deletedPdfCount,

      deletedProducts,

      deletedImages,
    });

  } catch (error) {
    console.error(
      "❌ Delete single PDF error:",
      error
    );

    return res.status(500).json({
      success: false,
      message:
        "Failed to delete PDF",
      error: error.message,
    });
  }
});
app.delete("/api/clear", (req, res) => {
  try {
    const files = fs.readdirSync(uploadDir);
    let deletedCount = 0;

    for (const file of files) {
      if (file.toLowerCase().endsWith(".pdf")) {
        fs.unlinkSync(path.join(uploadDir, file));
        deletedCount++;
      }
    }

    persistExtractedProducts([]);
    extractedProducts = [];

    return res.json({
      success: true,
      message: "Uploaded PDFs and extracted products cleared successfully",
      deletedFiles: deletedCount,
    });
  } catch (error) {
    console.error("Clear upload error:", error);
    return res.status(500).json({
      success: false,
      message: "Failed to clear uploaded PDFs",
      error: error.message,
    });
  }
});

// =====================================================
// GLOBAL ERROR HANDLER
// =====================================================

app.use((err, req, res, next) => {
  console.error("Server error:", err);
  return res.status(400).json({
    success: false,
    message: err.message,
  });
});

// =====================================================
// START SERVER
// =====================================================

const PORT = process.env.PORT || 5000;

app.listen(PORT, () => {
  console.log(`Ceramic AI Backend running on http://localhost:${PORT}`);
});