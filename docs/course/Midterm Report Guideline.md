Midterm Report Guideline
AI Language Model Integration
Guanyun Wang
Fu Jen Catholic University
2026.10.16
1Midterm
Problem & Domain Setup
• Four domains:
• 1. **Educational Technology (EdTech):** Interactive AI TAs,
personalized learning pathway recommenders, automated test
generation & diagnostic assistants.
• 2. **Smart Vision & Edge AI:** Edge AI hardware integration for
computer vision + LLM description generation, defect detection & real-
time alerting agents.
• 3. **Business & Enterprise Agents:** Smart customer service &
workflow assistants, market trend analysis agents, automated contract
auditing systems.
• 4. **Knowledge Services & RAG:** Enterprise/Campus RAG
knowledge base QA systems, academic literature summarization &
multi-dimensional comparison assistants.
2Midterm
Select Your Final Project Domain
3Midterm
Core Concept & Pedagogical Objective
• The mid-term report serves as a Proof of Concept (PoC)
checkpoint evaluating the transition from System 1 (Fast Intuitive
Prototyping) to System 2 (MCP Architecture & Verification).
• Rather than expecting a flawless final product, the mid-term
report requires students to demonstrate critical thinking by
identifying AI flaws and hallucinations before refactoring their
systems.
• Students must show how they plan to use the Model Context
Protocol (MCP) and Multi-Agent coordination to transform an
intuitive prototype into a trustworthy system.
4Midterm
Human Experience Accumulates;
Artificial Neural Networks Overwrite
COGNITIVE ARCHITECTURE Learning Dynamics
Sequential
Bottleneck
Catastrophic Forgetting
Learning new tasks overwrites previously optimized
parameters due to a lack of memory consolidation
mechanisms.
Capacity is not the issue: Failure stems from uniform
parameter updates rather than storage limits.
Isolated tasks: Lacks integrated real-time feedback
loops to preserve core foundational rules.
Lifelong
Plasticity
Cumulative Experience Building
New learning continuously updates value systems and
decision rules while preserving existing knowledge.
Value & Decision Framework (Evolved Model)
Foundational Sensorimotor Experience
Complementary memory systems: Hippocampus &
cortex work together to consolidate facts over time.
Dynamic refinement: Learning velocity exceeds
forgetting rate through continuous value updating.
Artificial Neural Networks Human Cognitive System
Success & Failure Feedback & Praise Social Interaction
5Midterm
Quick Prototyping Guidelines
• Core Development Principles
• Focus on Integration, Not Aesthetics: The purpose of this
prototype is to validate system integration (APIs, DBs, MCP
Servers) and document AI flaws—not to build a complex frontend.
• Keep Python Pure (save your time): Avoid heavyweight JavaScript
frameworks (React/Vue). Stick to pure Python UI libraries like
Gradio or Streamlit for rapid deployment.
6Midterm
7Midterm
4 Guiding Presentation Sections
for Students
(English Presentation!)
Fast prototyping using raw LLM APIs or basic
Prompt/RAG pipelines to expose model flaws.
Systematic verification using Model Context
Protocol Servers, DB/API tools, and audit agents.
System 1: Intuitive PoC System 2: MCP Refactoring
8Midterm
PRESENTATION STRUCTURE
4 Mandatory Presentation Sections
01 / 1.5 MINS
Domain & Problem
Clear target users and system
KPIs.
02 / 2.5 MINS
System 1 Demo
Live workflow walkthrough.
03 / 2.0 MINS
Flaw Diagnosis
2 concrete hallucination logs.
04 / 2.0 MINS
MCP Architecture
System 2 refactoring blueprint.
In total, you only have 8 minutes to present your midterm
Presentation should be in English
9Midterm
Problem Definition & Domain Setup
• Domain Selection: Teams (3–5 students) choose one of four
domain areas: Educational Technology (EdTech), Smart Vision &
Edge AI, Business AI Agents, or Knowledge Services & RAG.
• Problem Statement: Define the target users, real-world pain
points, and target system KPIs (e.g., latency, accuracy).
10Midterm
System 1 Prototype & Live/Video Demo
• Fast Prototyping: Demonstrate an initial working prototype built
using LLM APIs (OpenAI, Claude, etc.), basic Prompt Engineering,
or naive RAG pipelines. (including basic tools/ databases)
• Workflow Walkthrough: Show the core user interaction and basic
functional pipeline.
• (You can ask your AI to complete your fast prototyping)
11Midterm
AI Flaw & Hallucination Diagnosis
• Critical Inspection: Present at least 2 concrete failure cases
(e.g., hallucinations, logic errors, prompt injection vulnerabilities,
or context loss) discovered during testing.
• Verification Log v1.0: Document these failures in the initial draft
of the AI Verification Log, explaining why a basic LLM setup is
insufficient.
• Hint: Use edge-case testing (極端案例測試) on your AI prototype,
record the error case, and plan your future MCP optimization
architecture.
12Midterm
System 2 Refactoring & MCP Architecture
Plan
• MCP Server/Tools Plan: Outline which databases, APIs, or tools
will be encapsulated as MCP Servers during the second half of the
semester.
• Multi-Agent Verification: Design specialized audit or verification
agents to catch and correct System 1 errors automatically.
13Midterm
Criteria Weight Assessment Focus
Problem Definition 25% Clarity of real-world pain points and target system KPIs.
System 1 Prototype 25% Functional readiness of PoC and live workflow walkthrough.
AI Flaw Diagnosis 25% Depth of testing for hallucinations and LLM limits.
System 2 Architecture 15% Structural clarity of planned MCP Server/Tools integration.
Delivery & Defense 10% Time management and maturity during 3-minute Q&A.
ASSESSMENT MATRIX
Mid-Term Evaluation Rubric
14Midterm
Invited Experts (Final Presentation ) 18th Dec.
• Pei-Lo Hung, Research Fellow, Digital Humanities Research
Center, National Taiwan University
• Yu-Ting Kao, Assistant Professor, Graduate Institute of
Industrial Engineering, National Taiwan University
• Xi-An Chen, Senior AI Engineer, Google
15Midterm
