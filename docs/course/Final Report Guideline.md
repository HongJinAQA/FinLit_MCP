🎓 Final Project Implementation Guide: AI Language Model System Integration (Tentative)
期末報告(含期中)注意事項 (暫訂，因課程⼈數可能微調)
Instructor: Guan-Yun Wang
Email: 162944@mail.fju.edu.tw
Course: AI Language Model System Integration (Fall 2026)
📌 Core Project Objective
This course emphasizes System-Level Design and Trustworthy AI. Building a basic LLM wrapper is simple;
the challenge lies in leveraging the Model Context Protocol (MCP) and Context Management to architect
reliable, secure, and scalable enterprise-grade information systems.
This project embeds Dual-Process Theory into the software engineering lifecycle, guiding student teams (3–5
members) through a journey from intuitive prototyping (System 1) to rigorous system-level refactoring and
verification (System 2).
🛠 Step 1: The Dual-Process & MCP Development Workflow
All teams must follow the 6-stage development and verification lifecycle:
[1. Needs Analysis] ➔ [2. System 1 Prototype] ➔ [3. System 2 MCP Refactoring] ➔ [4.
Reflection] ➔ [5. Integration] ➔ [6. Defense]

1. Needs Analysis: Define real-world pain points, user personas, toolchains (APIs, DBs), and AI
   touchpoints.
2. System 1 Prototype (Fast Prototyping): Build an initial prototype using a single LLM or basic Prompt
   Engineering. Document initial flaws, hallucinations, security risks, or context loss.
3. System 2 MCP Refactoring & Verification (Technical Core):
   MCP Modularization: Encapsulate databases, external APIs, and validation tools into MCP
   Servers.
   Multi-Agent Coordination: Design specialized agents (e.g., Audit/Verification Agents) for
   automated output validation.
   Edge-Case Testing: Establish automated check mechanisms and guardrails to ensure system
   reliability.
4. Reflection Journal: Thoroughly record "Original Flaws ➔ MCP/Agent Verification Mechanisms ➔
   Refactored System Results".
5. System Integration: Deliver a fully functional prototype combining the frontend, MCP Server/Client,
   Agent Coordinator, and DB.
6. Oral Defense & Demo: Present system architecture and perform a live system demonstration.
   Final_report.md 2026-09-03
   1 / 4
   📂 Step 2: Project Domains (Choose One)
7. Educational Technology (EdTech): Interactive AI TAs, personalized learning pathway recommenders,
   automated test generation & diagnostic assistants.
8. Smart Vision & Edge AI: Edge AI hardware integration for computer vision + LLM description
   generation, defect detection & real-time alerting agents.
9. Business & Enterprise Agents: Smart customer service & workflow assistants, market trend analysis
   agents, automated contract auditing systems.
10. Knowledge Services & RAG: Enterprise/Campus RAG knowledge base QA systems, academic literature
    summarization & multi-dimensional comparison assistants.
    📂 Step 3: Mid-term
    📢 Mid-term Oral Presentation Guide & Evaluation
    Rubric
    📌 Purpose of the Mid-term Presentation
    The mid-term presentation serves as a Checkpoint & Proof of Concept (PoC). It evaluates your team's
    transition from System 1 (Intuitive Fast Prototyping) to the refactoring plan for System 2 (MCP
    Architecture & Verification).
    Rather than showing a finished product, you are required to demonstrate a critical view of AI—identifying its
    raw flaws, hallucinations, and security vulnerabilities before introducing Model Context Protocol (MCP) and
    Multi-Agent mechanisms.
    ⏱ Format & Presentation Requirements
    Time Limit: 8 minutes presentation + 3 minutes Q&A per team.
    Team Structure: Teams of 3–5 students. Every member must participate in the presentation.
    Language: English (EMI Course).
    Deliverables due on Presentation Day:
11. Presentation Slides (PPTX / PDF).
12. AI Verification Log v1.0 (Draft): Documenting initial System 1 outputs and identified flaws.
    📋 4 Core Content Sections Required in Your Presentation
    Your 8-minute presentation MUST cover the following 4 sections:
13. Problem Statement & Domain Choice (1.5 mins)
    Clearly define the real-world problem, target users, and pain points.
    Final_report.md 2026-09-03
    2 / 4
    State which domain group your project belongs to:
    EdTech / Smart Vision & Edge AI / Business Agents / Knowledge Services & RAG.
    Define expected system KPIs (e.g., accuracy, context length, response latency).
14. System 1 Prototype & Live/Video Demo (2.5 mins)
    Demonstrate your team's initial PoC prototype built using raw LLMs or basic Prompt/RAG pipelines.
    Show the primary workflow and basic user interaction.
15. AI Flaw & Hallucination Diagnosis (2 mins) ⚠ 【Crucial】
    Do NOT hide AI mistakes! Show them.
    Present at least 2 concrete failure cases discovered in your System 1 prototype:
    Hallucinations, logic errors, prompt injection risks, or context loss.
    Explain why a naive LLM setup failed to handle these cases.
16. System 2 Refactoring & MCP Architecture Blueprint (2 mins)
    Present your architectural plan for the second half of the semester:
    MCP Servers/Tools: Which DBs or external APIs will you package as MCP servers?
    Multi-Agent Coordination: How will you design specialized Verification/Audit Agents to catch System
    1 errors?
    📂 Step 4: Final
    💯 Mid-term Evaluation Rubric (100 Points Total)
    Your mid-term oral presentation will be evaluated based on the following criteria:
    Evaluation Criteria Weight Assessment Focus
17. Problem
    Definition & Scope 20% Clarity of real-world pain points, user persona, and feasibility of AI
    touchpoints.
18. System 1
    Prototype & PoC
    Demo
    25% Functional readiness of the initial prototype; effective live demo or
    video walkthrough.
19. AI Flaw & Critical
    Diagnosis 25%
    【Core Metric】 Depth of testing for hallucinations/vulnerabilities;
    ability to critically evaluate LLM limitations rather than blindly trusting
    AI outputs.
    Final_report.md 2026-09-03
    3 / 4
    Evaluation Criteria Weight Assessment Focus
20. MCP & System 2
    Architecture Plan 20% Structural clarity of planned MCP Server/Client components, context
    management, and Multi-Agent verification logic.
21. Delivery & Q&A
    Defense 10% Professionalism, time management (8 min limit), balanced team
    participation, and maturity during the Q&A session.
    📢 Final Presentation Guide & Evaluation Rubric
    📥 Deliverables
    Executable Prototype: GitHub repository link and a 3–5 minute system demonstration video.
    Final Report (Document): MCP system architecture diagrams, agent workflow diagrams, and context
    management specs.
    Verification Log & Reflection Journal: Detailed log tracking hallucination fixes and MCP refactoring
    steps.
    Oral Presentation & Live Defense.
    💯 Grading Rubric
    Evaluation Item Weight Description & Standard
22. MCP System Integration &
    Functionality 30% Completeness of architecture, MCP implementation quality,
    Multi-Agent/API/DB integration.
23. AI Verification Process
    (System 2) 30% 【Core】Rigour of verification guardrails and deep
    documentation of defect fixes.
24. Innovation & Problem
    Solving 20% Addressing real-world pain points with modular and scalable
    system design.
25. Oral Presentation &
    Defense 20% Clarity in explaining architecture logic and mature responses
    regarding security & model limits.
    ⚠ Course Policy: Reusing previous projects from basic Prompt / LLM courses is strictly prohibited!
    This course focuses on MCP implementation, Context Management, and Multi-Agent system
    integration. Submitting duplicate work will result in failure.
    Final_report.md 2026-09-03
    4 / 4
