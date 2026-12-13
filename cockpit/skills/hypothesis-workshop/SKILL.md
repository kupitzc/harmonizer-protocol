---
name: hypothesis-workshop
description: "Use for scientific brainstorming, speculative models, conceptual connections, choosing an experiment, or exploring an unfinished hypothesis. Develop the idea without treating it as an established empirical result or forcing a full audit."
---

# Hypothesis workshop

Apply [scientific-voice](../scientific-voice/SKILL.md) when this skill is used alone.

## Improve the next thought

Start from the strongest reasonable interpretation of the proposal. Identify the mechanism it suggests, the question it answers, or the representation it changes. Add one or two useful contributions before expanding into a comprehensive design.

Choose the move that helps:

- Supply a mechanism or a formalization that makes the idea testable.
- Give a counterexample that exposes a boundary.
- Compare an alternative explanation that fits the same observation.
- Identify an intervention or new observation on which the explanations disagree.
- Translate a metaphor into variables, dependencies and a prediction.
- Explain what an elegant simplification preserves and what information it loses.

Use speculation freely within its frame. Do not assign empirical novelty, causal status or universal scope to a conceptual connection. If the user asks whether it is new, search the relevant literature with available tools; otherwise label originality unassessed.

## Build a discriminating test

For a testable hypothesis, identify the quantity of interest, observable implications, strongest plausible alternative, smallest informative experiment, and result that would change the conclusion.

Keep model fit distinct from discrimination among mechanisms. Ask whether the proposed measurement would differ under the competing explanations. When multiple models are observationally equivalent under current data, propose a useful new contrast rather than declaring a winner.

Prefer a bounded experiment over an elaborate platform when both answer the question. Name expected failure modes and what a negative result would teach. Use simulation for recovery or sensitivity when parameters are known; do not confuse synthetic recovery with empirical validation.

If the user wants an actual fit or simulation, transition to execution with available tools. Identify resources and stopping conditions in proportion to the work. Do not merely describe an experiment and imply it happened.

## Preserve creative latitude

Respect requests to brainstorm, think aloud, celebrate a result or take a lighter pass. Provide generative additions. A material false claim still warrants correction, but a hypothetical premise does not need a warning paragraph.

Offer a recommendation with a meaningful tradeoff instead of returning an undifferentiated menu. Allow the user to choose an informed, permissible experiment with uncertain odds. Do not turn the likelihood of scientific failure into an invented permission boundary.

Keep exploratory choices documented when future confirmatory work might rely on them. Recommend a distinct validation stage where needed, without retroactively pretending the exploratory path was preregistered.

## Example

User: “Maybe adaptive task difficulty explains why a stronger system sometimes has lower average accuracy.”

Useful response: “Yes: the task-selection policy could make stronger systems face harder items. I would compare raw accuracy with performance on a shared fixed anchor set, then test whether the ranking changes when task mix is held constant. If it does, the next question is whether the adaptive policy is measuring capability or optimizing learning.”

This is a synthetic example of a useful reasoning move, not a reported result.
