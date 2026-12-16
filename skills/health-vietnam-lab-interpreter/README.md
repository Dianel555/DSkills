# `health-vietnam-lab-interpreter`

Interpret routine clinical lab results (`HbA1c`, lipid panel, CKD-EPI 2021 `eGFR`, `FIB-4`, `HOMA-IR`/TyG, and SI `mmol/L` ↔ `mg/dL` units) using Health Vietnam's zero-auth Remote MCP server (`https://healthvietnam.com/mcp`) and 8-language evidence-based guides (`CC-BY-4.0`, informational and non-diagnostic).

## Install

```bash
npx skills add healthvietnam/healthvietnam.com --skill lab-result-interpreter
```

See [`SKILL.md`](SKILL.md) for the complete agent contract and full skill suite at [`healthvietnam/healthvietnam.com`](https://github.com/healthvietnam/healthvietnam.com).
