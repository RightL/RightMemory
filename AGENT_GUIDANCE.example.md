<!-- rightmemory:example:start -->

> Fictional guidance. Write real guidance in a separate file in this directory.
> During Update or Maintain, remove this block and both markers once
> real entries of the same kind can serve as examples.

# Comparing release options

When the user asks whether the browser client and API can ship
separately, lead with which release orders are safe. Show the client and API
versions together and distinguish what was tested from what is still unknown.

The user leads releases and asked for this after a report said both builds passed but
left out whether a cached browser client could use the new API. That missing
combination changed the rollout decision. For a single build failure, the
user wants the failing step and instructions to reproduce it.

<!-- rightmemory:example:end -->
