import { useState } from "react";
import { Link } from "react-router-dom";

function PDFExtraction() {
  const [files, setFiles] = useState([]);
  const [loading, setLoading] = useState(false);
  const [message, setMessage] = useState("");
  const [extractSummary, setExtractSummary] = useState(null);
  const [progressStatus, setProgressStatus] = useState("");
  const [fileStatuses, setFileStatuses] = useState([]);

  // =====================================================
  // ADD NEW FILES WITHOUT REMOVING PREVIOUS FILES
  // =====================================================
  const handleFiles = (e) => {
    const selected = Array.from(e.target.files || []);

    setFiles((prev) => {
      // Existing files identified by name + size
      const existing = new Set(
        prev.map((file) => `${file.name}-${file.size}`)
      );

      // Skip duplicate files
      const newFiles = selected.filter(
        (file) => !existing.has(`${file.name}-${file.size}`)
      );

      return [...prev, ...newFiles];
    });

    setMessage("");
    setExtractSummary(null);
    setFileStatuses([]);

    // Allows selecting the same file again later
    e.target.value = "";
  };

  // =====================================================
  // REMOVE SINGLE FILE
  // =====================================================
  const removeFile = (index) => {
    setFiles((prev) => prev.filter((_, i) => i !== index));
    setMessage("");
    setExtractSummary(null);
    setFileStatuses([]);
  };

  // =====================================================
  // CLEAR CATALOG
  // =====================================================
  const handleClearCatalog = async () => {
    if (
      !window.confirm(
        "Clear all uploaded PDFs and extracted products? This cannot be undone."
      )
    ) {
      return;
    }

    try {
      const response = await fetch("http://localhost:5000/api/clear", {
        method: "DELETE",
      });

      const data = await response.json();

      if (!response.ok) {
        throw new Error(data.message || "Failed to clear catalog");
      }

      setFiles([]);
      setExtractSummary(null);
      setFileStatuses([]);
      setMessage("Extracted products and uploaded PDFs were cleared.");
    } catch (err) {
      setMessage(`Clear Error: ${err.message}`);
    }
  };
  // =====================================================
  // DELETE SINGLE EXTRACTED PDF
  // =====================================================
  const handleDeleteCatalog = async (file) => {
    if (
      !window.confirm(
        `Delete "${file.fileName || file.filename}" and all its extracted data? This cannot be undone.`
      )
    ) {
      return;
    }

    try {
      const response = await fetch(
        "http://localhost:5000/api/delete-pdf",
        {
          method: "DELETE",
          headers: {
            "Content-Type": "application/json",
          },
          body: JSON.stringify({
            filename: file.filename,
            fileName: file.fileName || file.filename,
          }),
        }
      );

      const data = await response.json();

      if (!response.ok) {
        throw new Error(
          data.message || "Failed to delete PDF"
        );
      }

      // Remove deleted PDF from progress list
      setFileStatuses((prev) =>
        prev.filter(
          (item) => item.filename !== file.filename
        )
      );

      // Remove deleted PDF from selected local files also
      setFiles((prev) =>
        prev.filter(
          (item) =>
            item.name !==
            (file.fileName || file.filename)
        )
      );

      // Update extraction summary
      setExtractSummary((prev) => {
        if (!prev) return prev;

        const deletedProductCount =
          data.deletedProducts || 0;

        return {
          ...prev,
          totalFiles: Math.max(
            0,
            (prev.totalFiles || 0) - 1
          ),
          successfulFiles:
            prev.files?.some(
              (item) =>
                item.filename === file.filename &&
                item.status === "success"
            )
              ? Math.max(
                  0,
                  (prev.successfulFiles || 0) - 1
                )
              : prev.successfulFiles,
          failedFiles:
            prev.files?.some(
              (item) =>
                item.filename === file.filename &&
                ["error", "failed"].includes(
                  item.status
                )
            )
              ? Math.max(
                  0,
                  (prev.failedFiles || 0) - 1
                )
              : prev.failedFiles,
          totalProducts: Math.max(
            0,
            (prev.totalProducts || 0) -
              deletedProductCount
          ),
          products: (prev.products || []).filter(
            (product) => {
              const sourceFile = String(
                product.sourceFile ||
                  product.source_pdf ||
                  ""
              ).toLowerCase();

              return (
                sourceFile !==
                String(
                  file.fileName || file.filename
                ).toLowerCase()
              );
            }
          ),
          files: (prev.files || []).filter(
            (item) =>
              item.filename !== file.filename
          ),
        };
      });

      setMessage(
        `Deleted ${
          file.fileName || file.filename
        }: ${data.deletedProducts || 0} products and ${
          data.deletedImages || 0
        } images.`
      );

      setProgressStatus("");
    } catch (err) {
      console.error(
        "❌ Delete catalog error:",
        err
      );

      setMessage(
        `Delete Error: ${err.message}`
      );
    }
  };
  // =====================================================
  // AI EXTRACTION
  // ONE PDF AT A TIME
  // =====================================================
  const handleExtraction = async () => {
    if (files.length === 0) {
      alert("Please select at least one PDF");
      return;
    }

    setLoading(true);
    setMessage("");
    setExtractSummary(null);
    setFileStatuses([]);

    try {
      // ==================================================
      // STEP 1: UPLOAD ALL PDFs
      // ==================================================
      setProgressStatus("Uploading catalog PDF(s)...");

      const formData = new FormData();

      files.forEach((file) => {
        formData.append("pdfs", file);
      });

      const uploadResponse = await fetch(
        "http://localhost:5000/api/upload",
        {
          method: "POST",
          body: formData,
        }
      );

      const uploadData = await uploadResponse.json();

      console.log("Upload Result:", uploadData);

      if (!uploadResponse.ok) {
        throw new Error(
          uploadData.message || "PDF upload failed"
        );
      }

      // ==================================================
      // Uploaded files from backend
      // ==================================================
      const uploadedFiles = (uploadData.files || []).map((file) => ({
        filename: file.filename,
        fileName: file.originalName,
      }));

      if (uploadedFiles.length === 0) {
        throw new Error("No files were uploaded");
      }

      // ==================================================
      // Initialize progress list
      // ==================================================
      const initialStatuses = uploadedFiles.map((file) => ({
        ...file,
        status: "queued",
        productCount: 0,
        product_count: 0,
        errors: [],
        failed_pages: [],
        pageWarnings: [],
      }));

      setFileStatuses(initialStatuses);

      // ==================================================
      // STEP 2: PROCESS EACH PDF ONE BY ONE
      // ==================================================
      const fileResults = [];

      let totalProducts = 0;
      let successCount = 0;
      let failCount = 0;

      for (let i = 0; i < uploadedFiles.length; i++) {
        const currentFile = uploadedFiles[i];

        console.log(
          `🚀 Processing ${i + 1}/${uploadedFiles.length}: ${currentFile.fileName}`
        );

        // -----------------------------------------------
        // Update current file -> processing
        // -----------------------------------------------
        setFileStatuses((prev) =>
          prev.map((file, index) =>
            index === i
              ? {
                  ...file,
                  status: "processing",
                }
              : file
          )
        );

        setProgressStatus(
          `[${i + 1}/${uploadedFiles.length}] Extracting: ${currentFile.fileName}...`
        );

        try {
          // -----------------------------------------------
          // SINGLE PDF REQUEST
          // -----------------------------------------------
          const extractResponse = await fetch(
            "http://localhost:5000/api/ai-extract-one",
            {
              method: "POST",
              headers: {
                "Content-Type": "application/json",
              },
              body: JSON.stringify({
                file: currentFile,
              }),
            }
          );

          const extractData = await extractResponse.json();

          console.log(
            `📄 ${currentFile.fileName} result:`,
            extractData
          );

          // -----------------------------------------------
          // Handle failed HTTP response
          // -----------------------------------------------
          if (!extractResponse.ok) {
            throw new Error(
              extractData.message ||
                extractData.error ||
                "PDF extraction failed"
            );
          }

          const productCount =
            extractData.productCount ??
            extractData.product_count ??
            0;

          const fileResult = {
            fileName: currentFile.fileName,
            filename: currentFile.filename,
            status: extractData.success
              ? "success"
              : "error",
            productCount,
            product_count: productCount,
            products: extractData.products || [],
            errors: extractData.errors || [],
            error: extractData.error || null,
            failed_pages: extractData.failed_pages || [],
            pageWarnings: extractData.pageWarnings || [],
            cached: extractData.cached || false,
          };

          fileResults.push(fileResult);

          // -----------------------------------------------
          // SUCCESS
          // -----------------------------------------------
          if (extractData.success) {
            totalProducts += productCount;
            successCount++;

            setFileStatuses((prev) =>
              prev.map((file, index) =>
                index === i
                  ? {
                      ...file,
                      status: "success",
                      productCount,
                      product_count: productCount,
                      errors: extractData.errors || [],
                      failed_pages:
                        extractData.failed_pages || [],
                      pageWarnings:
                        extractData.pageWarnings || [],
                    }
                  : file
              )
            );
          } else {
            // ---------------------------------------------
            // EXTRACTION FAILED
            // ---------------------------------------------
            failCount++;

            setFileStatuses((prev) =>
              prev.map((file, index) =>
                index === i
                  ? {
                      ...file,
                      status: "error",
                      productCount: 0,
                      product_count: 0,
                      errors:
                        extractData.errors || [
                          extractData.error ||
                            "Extraction failed",
                        ],
                      error: extractData.error || null,
                      failed_pages:
                        extractData.failed_pages || [],
                      pageWarnings:
                        extractData.pageWarnings || [],
                    }
                  : file
              )
            );
          }
        } catch (fileErr) {
          // -----------------------------------------------
          // ONE PDF FAILED — CONTINUE TO NEXT PDF
          // -----------------------------------------------
          console.error(
            `❌ Error processing ${currentFile.fileName}:`,
            fileErr
          );

          failCount++;

          const failedResult = {
            fileName: currentFile.fileName,
            filename: currentFile.filename,
            status: "error",
            productCount: 0,
            product_count: 0,
            products: [],
            errors: [
              fileErr.message || "Network error",
            ],
            error: fileErr.message || "Network error",
            failed_pages: [],
            pageWarnings: [],
          };

          fileResults.push(failedResult);

          setFileStatuses((prev) =>
            prev.map((file, index) =>
              index === i
                ? {
                    ...file,
                    status: "error",
                    productCount: 0,
                    product_count: 0,
                    errors: [
                      fileErr.message || "Network error",
                    ],
                    error:
                      fileErr.message || "Network error",
                  }
                : file
            )
          );
        }
      }

      // ==================================================
      // STEP 3: FINAL SUMMARY
      // ==================================================
      const summary = {
        success: successCount > 0,
        totalFiles: uploadedFiles.length,
        successfulFiles: successCount,
        failedFiles: failCount, 
        totalProducts,
        products: fileResults.flatMap(
          (file) => file.products || []
        ),
        files: fileResults,
      };

      console.log("🎉 Final Extraction Summary:", summary);

      setExtractSummary(summary);

      // Final progress message
      setProgressStatus(
        `Completed: ${successCount}/${uploadedFiles.length} catalog(s)`
      );

      // Final user message
      if (failCount > 0) {
        setMessage(
          `Extracted ${totalProducts} product(s) from ${successCount} of ${uploadedFiles.length} catalog(s). ${failCount} catalog(s) failed.`
        );
      } else {
        setMessage(
          `Extracted ${totalProducts} product(s) from all ${uploadedFiles.length} catalog(s).`
        );
      }
    } catch (err) {
      console.error("Extraction error:", err);

      setMessage(
        `Extraction Error: ${err.message}`
      );
    } finally {
      setLoading(false);

      // Keep final progress message briefly visible
      setTimeout(() => {
        setProgressStatus("");
      }, 3000);
    }
  };

  return (
    <div>
      {/* TOPBAR */}
      <div className="topbar">
        <div>
          <p className="eyebrow">AI DOCUMENT INTELLIGENCE</p>
          <h1>PDF Extraction</h1>
        </div>

        <div className="top-actions">
          <button className="icon-button" title="Help">
            ?
          </button>

          <div className="profile">
            <div className="avatar">K</div>
            <div>
              <strong>Admin</strong>
              <span>Workspace</span>
            </div>
          </div>
        </div>
      </div>

      {/* PAGE HEADER */}
      <div className="extraction-header">
        <div>
          <span className="hero-badge">
            ✦ AI EXTRACTION ENGINE v4.5
          </span>

          <h2>
            Extract ceramic & bathware
            <span> product intelligence.</span>
          </h2>

          <p>
            Upload one or multiple ceramic, bathware, faucet, and
            sanitaryware catalogs. Ceramic AI will identify product
            codes, names, dimensions, surfaces, finishes, colors,
            collections, and source images when supported by the PDF.
          </p>
        </div>

        <div className="extraction-stat">
          <span>SUPPORTED</span>
          <strong>Multi-PDF</strong>
          <small>One-by-One Extraction</small>
        </div>
      </div>

      {/* UPLOAD CARD */}
      <section className="workspace extraction-workspace">
        <div className="section-heading">
          <div>
            <span className="step-label">STEP 01</span>
            <h3>Select product catalogs</h3>
          </div>

          <span className="file-limit">
            PDF • Multi-file support
          </span>
        </div>

        <label className="big-dropzone">
          <input
            type="file"
            accept=".pdf,application/pdf"
            multiple
            hidden
            onChange={handleFiles}
          />

          <div className="big-upload-icon">↑</div>

          <h3>
            Drop your ceramic & bathware catalogs here
          </h3>

          <p>
            Drag & drop multiple PDF files or
            <span> browse files</span>
          </p>

          <small>
            Select multiple catalogs to process together
          </small>
        </label>

        {/* FILE LIST */}
        {files.length > 0 && (
          <div className="files-panel">
            <div className="files-header">
              <strong>
                {files.length} document
                {files.length > 1 ? "s" : ""} selected
              </strong>

              <span>
                Ready for AI processing
              </span>
            </div>

            {files.map((file, index) => (
              <div
                className="file-row"
                key={`${file.name}-${file.size}-${index}`}
              >
                <div className="file-left">
                  <div className="pdf-icon">PDF</div>

                  <div>
                    <strong>{file.name}</strong>

                    <span>
                      {(file.size / 1024 / 1024).toFixed(2)} MB
                    </span>
                  </div>
                </div>

                <button
                  className="remove-button"
                  type="button"
                  onClick={() => removeFile(index)}
                  disabled={loading}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}

        {/* PROCESSING PREVIEW */}
        <div className="extraction-fields">
          <div className="section-heading">
            <div>
              <span className="step-label">STEP 02</span>
              <h3>AI extraction schema</h3>
            </div>

            <span className="ai-live">
              ● ENGINE ONLINE
            </span>
          </div>

          <div className="field-chips">
            <span>Product Code / SKU</span>
            <span>Product Name</span>
            <span>Category</span>
            <span>Collection</span>
            <span>Finish & Texture</span>
            <span>Size & Dimensions</span>
            <span>Cropped Images</span>
            <span>Tile Surfaces</span>
            <span>Sanitaryware Specs</span>
          </div>
        </div>

        {/* ACTION */}
        <div className="action-area">
          <div className="processing-note">
            <span>✦</span>

            {loading
              ? progressStatus ||
                "AI engine is analyzing catalogs..."
              : "AI will extract each catalog one by one and save results immediately."}
          </div>

          <div className="extraction-actions">
            <button
              className="process-button"
              disabled={files.length === 0 || loading}
              onClick={handleExtraction}
            >
              <span>✦</span>

              {loading
                ? "Processing Catalogs..."
                : "Start AI Extraction"}

              <span>→</span>
            </button>

            <button
              className="clear-catalog-button"
              type="button"
              disabled={loading}
              onClick={handleClearCatalog}
            >
              Clear / Delete catalog
            </button>
          </div>
        </div>

        {/* CATALOG PROGRESS */}
        {fileStatuses.length > 0 && (
          <div className="files-panel extraction-progress-list">
            <div className="files-header">
              <strong>Catalog progress</strong>

              <span>
                {
                  fileStatuses.filter((file) =>
                    ["success", "error", "failed"].includes(
                      file.status
                    )
                  ).length
                }{" "}
                / {fileStatuses.length} complete
              </span>
            </div>

            {fileStatuses.map((file, index) => (
              <div
                className="file-row"
                key={`${file.filename}-${index}`}
              >
                <div className="file-left">
                  <div className="pdf-icon">
                    PDF
                  </div>

                  <div>
                    <strong>
                      {file.fileName || file.filename}
                    </strong>

                    <span>
                      {file.status === "success"
                        ? `${file.product_count ?? file.productCount ?? 0} products extracted${
                            file.failed_pages?.length
                              ? `; ${file.failed_pages.length} failed pages`
                              : ""
                          }${
                            file.pageWarnings?.length
                              ? `; ${file.pageWarnings.length} page warnings`
                              : ""
                          }`
                        : ["error", "failed"].includes(
                            file.status
                          )
                        ? file.error ||
                          (file.errors || [
                            "Extraction failed",
                          ]).join("; ")
                        : file.status === "processing"
                        ? "Extracting products and images..."
                        : "Waiting to process"}
                    </span>

                    {file.pageWarnings?.length > 0 && (
                      <details>
                        <summary>
                          Pages needing review
                        </summary>

                        <ul>
                          {file.pageWarnings.map(
                            (warning, warningIndex) => (
                              <li
                                key={`${warning.page}-${warningIndex}`}
                              >
                                Page {warning.page}:{" "}
                                {warning.warning}
                              </li>
                            )
                          )}
                        </ul>
                      </details>
                    )}
                  </div>
                </div>

                               <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    gap: "10px",
                  }}
                >
                  <span
                    className={`extraction-file-status ${file.status}`}
                  >
                    {file.status}
                  </span>

                  <button
                    type="button"
                    disabled={loading}
                    onClick={() =>
                      handleDeleteCatalog(file)
                    }
                    style={{
                      padding: "7px 12px",
                      borderRadius: "7px",
                      border: "1px solid #7f1d1d",
                      background: "#2a1111",
                      color: "#f87171",
                      cursor: loading
                        ? "not-allowed"
                        : "pointer",
                      fontWeight: "600",
                      fontSize: "0.8rem",
                    }}
                    title="Delete this PDF and its extracted data"
                  >
                    Delete
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* RESULT MESSAGE & SUMMARY */}
        {message && (
          <div
            style={{
              marginTop: "24px",
              padding: "20px",
              borderRadius: "12px",
              background:
                extractSummary?.successfulFiles > 0
                  ? "#0e1e17"
                  : "#1a1616",
              border:
                extractSummary?.successfulFiles > 0
                  ? "1px solid #165b38"
                  : "1px solid #6b2020",
              color:
                extractSummary?.successfulFiles > 0
                  ? "#4ade80"
                  : "#f87171",
              fontWeight: "600",
            }}
          >
            <div
              style={{
                display: "flex",
                justifyContent: "space-between",
                alignItems: "center",
              }}
            >
              <span>{message}</span>

              {extractSummary &&
                extractSummary.successfulFiles > 0 && (
                  <Link
                    to="/products"
                    style={{
                      background: "#22c55e",
                      color: "#000",
                      padding: "8px 16px",
                      borderRadius: "8px",
                      textDecoration: "none",
                      fontWeight: "700",
                      fontSize: "0.9rem",
                    }}
                  >
                    View Extracted Products →
                  </Link>
                )}
            </div>

            {extractSummary?.files && (
              <div
                style={{
                  marginTop: "15px",
                  paddingTop: "12px",
                  borderTop: "1px solid #233e30",
                }}
              >
                <small
                  style={{
                    color: "#9ca3af",
                    display: "block",
                    marginBottom: "8px",
                  }}
                >
                  Catalog Breakdown:
                </small>

                {extractSummary.files.map(
                  (fileRes, idx) => (
                    <div
                      key={idx}
                      style={{
                        display: "flex",
                        justifyContent:
                          "space-between",
                        fontSize: "0.85rem",
                        padding: "4px 0",
                        color:
                          fileRes.status === "success"
                            ? "#a7f3d0"
                            : "#fca5a5",
                      }}
                    >
                      <span>
                        📄{" "}
                        {fileRes.fileName ||
                          fileRes.filename}
                      </span>

                      <span>
                        {fileRes.status === "success"
                          ? `✓ ${
                              fileRes.product_count ??
                              fileRes.productCount ??
                              0
                            } products${
                              fileRes.failed_pages
                                ?.length
                                ? ` • ${fileRes.failed_pages.length} failed pages`
                                : ""
                            }`
                          : `✗ ${
                              fileRes.error ||
                              (
                                fileRes.errors || [
                                  "Failed",
                                ]
                              ).join("; ")
                            }`}
                      </span>
                    </div>
                  )
                )}
              </div>
            )}
          </div>
        )}
      </section>
    </div>
  );
}

export default PDFExtraction;