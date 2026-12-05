# Security Policy

## Architectural Privacy & Security Boundaries
- **Zero-Secret Logging**: `strata-gateway` never logs API keys, `Authorization` headers, `XAI_API_KEY`, or prompt text to audit logs. Keys are stored only as per-key salted SHA-256 digests (`KeyStore`).
- **SSRF / LFI Blocking**: `strata-gateway` blocks all remote HTTP(S) image URLs and local filesystem paths on multimodal inference endpoints; only size-bounded inline base64 raster images are accepted.
- **Legal PII Egress Gate**: `legaltech-mcp` provides reversible local redaction (`legal_mask_pii`) and an outbound safety gate (`legal_audit_egress`) to verify zero unmasked personal identifiers before cloud LLM calls.
- **Zero Personal Data in Repository**: All test fixtures and demonstration datasets in this repository are synthetic. Proprietary quantitative trading modules remain closed-source and excluded from this repository.

## Reporting a Vulnerability
Please open a private security advisory on GitHub or contact the maintainer via GitHub profile links.
