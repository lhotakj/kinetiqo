# Kinetiqo AI Disclaimer & Usage Guidelines

> **Document Path**: `docs/AI-disclaimer.md`  
> **Code Scope**: `src/kinetiqo/chat/`, `src/kinetiqo/mcp/`, `src/kinetiqo/strava_description.py`, `src/kinetiqo/web/templates/chat.html`  
> **Concepts Source**: [docs/concepts/ai-concept.md](concepts/ai-concept.md)  
> **Summary**: Mandatory informational, accuracy, medical, and user-responsibility guidelines governing AI-generated insights across Kinetiqo Chat, Activity Coach, and description agents.

---

## 1. Functional Overview

- **Informational & Educational Notice**: Applies to all AI-generated summaries, coaching analysis, pattern recognition, and description agent responses in Kinetiqo.
- **Not Medical Advice or Professional Coaching**: AI outputs are automated interpretations and must never substitute for clinical medical evaluation, injury diagnosis, or personalized coaching judgment.
- **User Verification Duty**: Athletes remain responsible for evaluating AI-generated conclusions directly against underlying recorded telemetry before altering training load or medical decisions.

---

## 2. Technical Details & Architecture

### Accuracy & Calculation Separation
- **Calculated Telemetry Metrics** (FTP, MMP, CTL/ATL/TSB, weather summaries) are deterministic formulas over recorded data, though subject to sensor errors or missing history.
- **AI Interpretations** are probabilistic language-model syntheses that can misread edge cases, omit unrecorded wellness factors (illness, sleep, injury, nutrition), or hallucinate arithmetic unless verified against the underlying data.
- Different AI providers and models (`Google Gemini`, `OpenRouter`, `Claude`, `Mistral`, `Ollama`, etc.) can yield differing analyses from identical activity payloads.

---

## 3. Implementation Details & Code Map

| Component | Path | Notes |
|---|---|---|
| Legal & Safety Notice Route / Links | `src/kinetiqo/web/templates/chat.html`, `base.html` | Surfaces AI disclaimer link in chat and documentation |
| Chat & Coach Execution | `src/kinetiqo/chat/service.py`, `agent_runner.py` | Grounded prompt execution & provenance inspection |

---

## 4. Web UI, Routes, CLI & Configuration

- Surfaced across `/chat` AI Chat and `/activity/<id>` AI Coach interfaces alongside transparent `"Data used"` tool-provenance expandable tracecards.
- **No Warranty Scope**: Provided without guarantee of analytical completeness or outcome suitability, subject to applicable non-excludable law and the repository software license.

---

## 5. Known Issues, Limitations & Operational Notes

- **Hallucination & Metric Misinterpretation Risk**: Always cross-check numeric outputs in AI summaries directly against `/activities`, `/activity/<id>`, `/fitness`, and `/powerskills`.
- **Feedback Channels**: Inaccurate interpretations caused by prompt/tool schema edge cases should be reported against underlying telemetry samples via project feedback channels.

---

## 6. Visual Artifacts & Related Docs

- AI Chat & Multi-Provider Architecture: [docs/AI.md](AI.md)
- MCP Tooling Guide: [docs/MCP.md](MCP.md)
- Named AI Strava Agents: [docs/UPDATE_STRAVA.md](UPDATE_STRAVA.md)
