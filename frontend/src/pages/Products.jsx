import { Fragment, useEffect, useState } from "react";
import axios from "axios";

function Products() {
  const [search, setSearch] = useState("");
  const [category, setCategory] = useState("All");
  const [collection, setCollection] = useState("All");
  const [products, setProducts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  // ==========================================
  // Get products from backend
  // ==========================================
  useEffect(() => {
    const getProducts = async () => {
      try {
        setLoading(true);
        setError("");

        const response = await axios.get("http://localhost:5000/api/products", {
          timeout: 60000,
        });

        if (response.data.success && Array.isArray(response.data.products)) {
          const allProducts = response.data.products;
          setProducts(allProducts);

          if (allProducts.length === 0) {
            setError("No products found. Upload and extract catalogs from the PDF Extraction page.");
          }
        } else {
          setError(response.data.message || "Product data not found");
        }
      } catch (err) {
        console.error("Products API failed:", err);
        if (err.response) {
          setError(err.response.data?.message || `Backend error: ${err.response.status}`);
        } else if (err.request) {
          setError("Cannot reach backend server. Please ensure Node.js is running on port 5000.");
        } else {
          setError(err.message || "Failed to load products.");
        }
      } finally {
        setLoading(false);
      }
    };

    getProducts();
  }, []);

  // ==========================================
  // Filter products
  // ==========================================
  const displayValue = (value) => {
    if (value == null || value === "") {
      return null;
    }
    if (Array.isArray(value)) {
      const items = value.filter((item) => item != null && item !== "");
      return items.length ? items.join(", ") : null;
    }
    return String(value);
  };

  const handleClearCatalog = async () => {
    if (!window.confirm("Clear all extracted products and uploaded PDFs?")) {
      return;
    }
    try {
      const response = await axios.delete("http://localhost:5000/api/clear");
      if (response.data.success) {
        setProducts([]);
        setError("Catalog cleared. Upload PDFs from the PDF Extraction page.");
      }
    } catch (err) {
      setError(err.response?.data?.message || "Failed to clear catalog.");
    }
  };

  const filteredProducts = products.filter((product) => {
    const productName = product.product_name || product.productName || "";
    const productCode = product.sku || product.productCode || "";
    const productColl = product.collection || "";

    const matchesSearch =
      productName.toLowerCase().includes(search.toLowerCase()) ||
      productCode.toLowerCase().includes(search.toLowerCase()) ||
      productColl.toLowerCase().includes(search.toLowerCase());

    const matchesCategory =
      category === "All" || product.category === category;

    const matchesCollection =
      collection === "All" || product.collection === collection;

    return matchesSearch && matchesCategory && matchesCollection;
  });

  const groupedProducts = filteredProducts.reduce((groups, product) => {
    const sourceFile = product.source_pdf || product.sourceFile || "Catalog name unavailable";
    (groups[sourceFile] ||= []).push(product);
    return groups;
  }, {});

  // Dynamic filter options
  const categories = [
    "All",
    ...new Set(products.map((p) => p.category).filter(Boolean)),
  ];

  const collections = [
    "All",
    ...new Set(products.map((p) => p.collection).filter(Boolean)),
  ];

  // Export JSON
  const exportJSON = () => {
    const dataStr = JSON.stringify(products, null, 2);
    const blob = new Blob([dataStr], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `ceramic-products-${Date.now()}.json`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  };

  if (loading) {
    return (
      <div className="products-loading">
        <h2>Loading extracted products...</h2>
        <p>Fetching structured catalog database from Ceramic AI.</p>
      </div>
    );
  }

  if (error && products.length === 0) {
    return (
      <div className="products-error">
        <h2>No Product Data</h2>
        <p>{error}</p>
      </div>
    );
  }

  return (
    <div>
      {/* TOPBAR */}
      <div className="topbar">
        <div>
          <p className="eyebrow">CERAMIC & BATHWARE INTELLIGENCE</p>
          <h1>Products Library</h1>
        </div>

        <div className="top-actions">
          <button className="icon-button" title="Help">?</button>

          <div className="profile">
            <div className="avatar">K</div>
            <div>
              <strong>Admin</strong>
              <span>Workspace</span>
            </div>
          </div>
        </div>
      </div>

      {/* HEADER CARD */}
      <section className="products-hero">
        <div>
          <span className="hero-badge">✦ EXTRACTED CATALOG DATABASE</span>

          <h2>
            Your ceramic & bathware
            <span> product library.</span>
          </h2>

          <p>
            Browse, search and export product data extracted from all uploaded catalogs.
            Browse and export product data, dimensions, surfaces, finishes, and source images.
          </p>
        </div>

        <div className="product-total">
          <span>TOTAL PRODUCTS</span>
          <strong>{products.length}</strong>
          <small>AI extracted records</small>
        </div>
      </section>

      {/* PRODUCTS SECTION */}
      <section className="products-section">
        <div className="products-toolbar">
          <div>
            <span className="step-label">CATALOG REPOSITORY</span>
            <h3>Extracted products ({filteredProducts.length})</h3>
          </div>

          <div className="products-toolbar-actions">
            <button className="export-button" onClick={exportJSON}>
              ↓ Export JSON
            </button>
            <button className="clear-catalog-button" type="button" onClick={handleClearCatalog}>
              Clear / Delete
            </button>
          </div>
        </div>

        {/* SEARCH + FILTERS */}
        <div className="product-filters" style={{ display: "flex", gap: "12px", flexWrap: "wrap" }}>
          <div className="search-box" style={{ flex: "1", minWidth: "250px" }}>
            <span>⌕</span>
            <input
              type="text"
              placeholder="Search by code, product name, or collection..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>

          <select
            value={category}
            onChange={(e) => setCategory(e.target.value)}
            style={{ minWidth: "180px" }}
          >
            {categories.map((cat) => (
              <option key={cat} value={cat}>
                {cat === "All" ? "All Categories" : cat}
              </option>
            ))}
          </select>

          {collections.length > 2 && (
            <select
              value={collection}
              onChange={(e) => setCollection(e.target.value)}
              style={{ minWidth: "180px" }}
            >
              {collections.map((coll) => (
                <option key={coll} value={coll}>
                  {coll === "All" ? "All Collections" : `Collection: ${coll}`}
                </option>
              ))}
            </select>
          )}
        </div>

        <div className="catalog-product-groups">
          {Object.entries(groupedProducts).map(([sourceFile, catalogProducts]) => (
            <Fragment key={sourceFile}>
              <div className="catalog-group-heading">
                <h3>{sourceFile}</h3>
                <span>{catalogProducts.length} products</span>
              </div>
              <div className="product-card-grid">
                {catalogProducts.map((product, index) => {
                  const image = product.product_image || product.image;
                  const name = displayValue(product.product_name || product.productName);
                  const sku = displayValue(product.sku || product.productCode);
                  const fields = [
                    ["SKU", sku],
                    ["Collection", displayValue(product.collection)],
                    ["Floor/Wall", displayValue(product.application)],
                    ["Size", displayValue(product.size)],
                    ["Actual size", displayValue(product.actual_size)],
                    ["Finish", displayValue(product.finish)],
                    ["Surface", displayValue(product.surface)],
                    ["Texture", displayValue(product.texture)],
                    ["Colour", displayValue(product.colour || product.color)],
                    ["Design", displayValue(product.design)],
                    ["Thickness", displayValue(product.thickness)],
                    ["Price", displayValue(product.price)],
                    ["Source PDF", displayValue(product.source_pdf || product.sourceFile)],
                    ["Source Page", displayValue(product.source_page ?? product.sourcePage)],
                  ].filter(([, value]) => value);
                  return (
                    <article className="product-card" key={`${sourceFile}-${product.source_page || product.sourcePage || "page"}-${index}`}>
                      <div className="product-card-image">
                        {image ? (
                          <>
                            <img
                              src={`http://localhost:5000/${image}`}
                              alt={name || "Extracted product"}
                              onError={(e) => {
                                e.currentTarget.style.display = "none";
                                const label = e.currentTarget.parentElement?.querySelector(".missing-image-label");
                                if (label) label.hidden = false;
                              }}
                            />
                            <span className="missing-image-label" hidden>No reliable image</span>
                          </>
                        ) : (
                          <span title={product.imageReason || "No reliable product image could be matched."}>
                            No reliable image
                          </span>
                        )}
                      </div>
                      <div className="product-card-body">
                        <h4>{name || sku || "Product evidence only"}</h4>
                        {fields.map(([label, value]) => (
                          <div className="product-card-field" key={label}>
                            <span>{label}</span>
                            <strong>{value}</strong>
                          </div>
                        ))}
                      </div>
                    </article>
                  );
                })}
              </div>
            </Fragment>
          ))}

          {filteredProducts.length === 0 && (
            <div className="no-products">
              <div>⌕</div>
              <h3>No matching products found</h3>
              <p>Try clearing your search or category/collection filters.</p>
            </div>
          )}
        </div>

        {/* FOOTER */}
        <div className="products-footer">
          <span>
            Showing {filteredProducts.length} of {products.length} products
          </span>
          <span>✦ Powered by Ceramic AI Engine</span>
        </div>
      </section>
    </div>
  );
}

export default Products;