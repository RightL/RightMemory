# Reusable Work Experience and Skills

## Core

**Preserve what would let a future agent repeat meaningful work with much less help from the user.** Judge what is useful to learn in light of what the user was trying to accomplish. Learn the method and the judgment that made the result useful, including the user's contributions, success criteria, relevant resources, and consequential failures or uncertainty.

Retain a useful experience even when it is not ready to become a skill. Generalize when the evidence supports a recurring situation, while leaving future agents room to adapt the method to new inputs and better tools.

This core governs both candidate updates and requested maintenance. The task determines the scope; the learning purpose remains the same.

## Judgment

Consider whether similar work is likely to recur and whose future work the experience would help. Preserve what it adds beyond what you could work out, do, or find with reasonable thought and effort, given a short request and available project context. Remove material that adds no such value rather than merely shortening it.

Preserve the conditions that explain why a method worked, the checks that distinguish an acceptable result, and the reusable scripts or examples that avoid rebuilding it. Link maintained project resources when they already carry that value; include assets when the skill needs a durable, self-contained resource.

Separate observed outcomes from proposed improvements. A successful run supports the conditions exercised, not every possible input. A further replay can resolve a concrete uncertainty, but creating or improving a skill does not require a ritual test or a fixed number of repetitions.

Keep user intent and result standards stable while allowing implementation details and model-specific guidance to evolve. Avoid turning an incidental choice, one machine's settings, or a temporary workaround into a universal step.

## Stored State

Use `learning/experiences/` for useful work cases whose lessons remain partial or contextual. Use `learning/skills/<slug>/SKILL.md` and supporting assets for reusable skills. A skill should make its purpose and applicability easy to recognize and contain enough method, judgment, and resources to use it; no fixed body template is required.

**Keep each experience file focused on one coherent work case or recurring problem area, and keep `SKILL.md` focused on the core procedure and applicability.** Split distinct cases into separate files rather than growing a catch-all log, and place bulky reference material, templates, or scripts in supporting files under the skill directory.

Graph-linked `S#` instruction resources remain supported. Improve a relevant existing skill or experience before creating a duplicate, and preserve its working references when reorganizing it.

Behavioral preferences and user-redirection cases belong to the guidance curator when their value concerns how agents should work generally. Preserve work-specific method and outcome evidence here. Retaining the same evidence in more than one domain should add distinct value in each.

## Worked Examples

These fictional alternatives show how far the evidence supports generalizing. Choose the form that adds value without copying the same case into both.

One observed outcome in `learning/experiences/packet-labels.md`

```md
# Drifting seed packet labels

On the library printer the first row lined up, but the last row clipped the
lot codes. Printing the same PDF at actual size fixed that sheet. We have
not checked the branch printer or other label stock.
```

A reusable method in `learning/skills/check-label-alignment/SKILL.md`

```md
# Check label alignment before a print run

When a PDF must match a pre-cut sheet, print one proof on plain paper at
actual size. Hold it against the label stock up to a light.

- If every row shifts equally, check the feed position and page margins.
- If the error grows down the page, check scaling, page size and row spacing
  before moving individual labels.

Repeat the overlay with the longest name. Check the first and last rows
and both outer columns for clipped text or codes crossing a cut line.
```

## Maintenance

Judge the affected experience or skill as a whole against the core, including whether existing material still adds value. Reconcile later uses, failures, and user interventions with the current experience or skill, keeping the context needed to understand the evidence without accumulating routine task history. Clarify applicability, improve the resources, or retire misleading instructions when the evidence warrants it. Preserve useful experience rather than manufacturing a polished skill from insufficient evidence.

Update starts from shared candidate evidence; Maintain starts from existing material within the requested scope. Completing an update records a judgment, including when nothing merits retention. The program owns candidate removal, claims, and processing receipts; maintenance does not consume pending evidence.
