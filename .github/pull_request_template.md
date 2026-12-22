## What

<!-- What changes for whom, in a few lines. Link the decision row or ADR. -->

## Reused

<!-- Required on a code PR. What the DRY search found, by path, and what this
reuses: helpers, predicates, mappings, schemas, errors, limit checks, test
helpers. For anything new, why nothing existing fits. Copies this PR
consolidates, and where every caller moved. -->

-

## Build principles

<!-- One line each: how this meets them (CLAUDE.md non-negotiable 12). -->

- **For now:**
- **To scale:**
- **Securely:**
- **To fit or meet industry standard:** <!-- name the reference -->

## Decisions

<!-- Choices made without the owner (rule 8): the options weighed and why. -->

## Verification

- [ ] Each new test watched failing first
- [ ] Mutation batch on each new guard (Tier 1 and 2)
- [ ] DRY review agent on this diff; every copy consolidated
- [ ] `/code-review` and `/security-review` findings fixed or answered
- [ ] Frontend told before merge, if a response field or enum changes
