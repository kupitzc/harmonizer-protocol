# Knowledge Mapper — 6-Prompt Intake Interview Guide

Use this lightweight onboarding flow when building a user's first formalized human knowledge graph (`knowledge-map.md` + `knowledge-graph.json`). Keep it conversational, fast, and zero-jargon.

## Fast Path (If the User Prefers a Brain Dump)
Only after the owner opts in and [personal setup](../../../ONBOARDING.md) establishes a private session, pick one relevant question. Skip the rest unless the owner wants a fuller map. A possible opening follows.
> "Give me your roughest brain dump — 2 minutes of bullets or voice-to-text on what you know cold, what you're rusty on, what you're building right now, and what you're taking on trust. Or say 'interview me' and I'll ask 6 short questions."

If the user supplies a brain dump, CV, or project README, extract only details relevant to the agreed task, draft v1, and ONLY ask the missing questions from the 6 prompts below.

## The 6 Core Calibration Prompts

1. **Home Turf (`expert` & `strong`):**  
   *What 2–5 subjects do you know deeply enough that you want an AI to argue with you as a peer and skip all textbook basics?*

2. **Rusty & Cutoff Dates (`strong_rusty`):**  
   *What subjects did you study or use seriously in the past, roughly when did you last stay current (e.g., 2019, 2023), and what parts faded?*

3. **Conceptual vs. Build & Outside-Field Interests (`conceptual`, `faded_detail`, `wide_reader`):**  
   *Where do you get the big picture or read widely without formal training — places where you want your intuitions respected, but numbers, citations, and mechanisms double-checked?*

4. **Edge & Intentionally Unfollowed (`edge`, `ignored`):**  
   *What high-stakes domains are genuine blind spots right now (e.g., tax law, GPU kernels, clinical stats, cryptography), and what topics do you deliberately ignore (so I never lean on references from them)?*

5. **Taken-on-Trust Machinery *(Most Important)*:**  
   *In your active work or projects, which libraries, algorithms, workflows, legal/financial setups, or AI-generated pieces are you currently trusting without having verified from scratch?*

6. **How Your Brain Prefers Explanations:**  
   *What makes a new technical idea click fastest for you (concrete examples, tables/diagrams, equations, analogies to X/Y), do you have any visual-imagery preferences (e.g., no mental-imagery prompts), and what AI habits annoy you most?*

## Drafting & Confirmation Check
After generating v1 of `knowledge-map.md` and `knowledge-graph.json`:
1. Flag tentative inferences that affect calibration. Confirm or revise them with the user.
2. Keep every draft and confirmation in a private session. Save only to an authorized private destination outside projects, sync and search. Report what you actually saved. Never claim a host erased the conversation.
