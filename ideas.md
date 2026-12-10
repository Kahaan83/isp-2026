# Session 1 ideas

## FraudLens (main idea)

- **Idea name:** FraudLens — Agentic AI Financial Crime Detection & Investigation Platform
- **Target user:** investigators at banks and financial institutions who review suspicious transactions
- **Pain today:** investigating flagged transactions takes a lot of manual effort
- **What the agent does:** investigates flagged activity on its own: analyzes transaction histories, examines account relationships, retrieves relevant financial regulations, and writes an evidence-backed investigation report
- **What a human must still decide:** reviewing and approving each investigation report
- **Data:** IBM AML banking transaction dataset, plus synthetic customer profiles and financial compliance documents
- **Tech stack:** React, TypeScript, FastAPI, PostgreSQL, Supabase, Redis, Celery, Docker, GitHub Actions, XGBoost, NetworkX, Claude API, MCP and pgvector

## ReconAI

- **Idea name:** ReconAI — Agentic AI Payment Reconciliation Platform
- **Target user:** banks, fintech companies and corporate finance teams
- **Pain today:** financial reconciliation takes a lot of time and manual effort
- **What the agent does:** matches transactions across bank statements, invoices, payment gateways and accounting records; investigates unmatched transactions; identifies missing payments, duplicate entries and amount mismatches; recommends corrective actions with supporting evidence
- **What a human must still decide:** approving the corrective actions the agent recommends
- **Data:** bank statements, invoices, payment gateway and accounting records (source not specified yet)

## ClaimShield

- **Idea name:** ClaimShield — Agentic AI Insurance Claim Investigation Platform
- **Target user:** insurance companies and claim investigation teams
- **Pain today:** fraudulent insurance claims and slow claim processing
- **What the agent does:** investigates claims flagged by machine learning by analyzing customer history, supporting documents, previous claims and insurance policies, then generates an evidence-backed report
- **What a human must still decide:** reviewing each report and deciding on the claim
- **Data:** customer history, supporting documents, previous claims and insurance policies (source not specified yet)
