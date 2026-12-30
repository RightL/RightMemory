<!-- rightmemory:example:start -->

> Fictional work experience. Record real experiences in separate files in this directory.
> During Update or Maintain, remove this block and both markers once
> real entries of the same kind can serve as examples.

# An older client stopped after the first page

The staging smoke test passed with the new browser client and API. A tester
using the previous client saw only the first page of results. Both clients
received HTTP 200 for the first page.

The tester supplied a saved search with more results than fit on one page.
Replaying it showed that the new API sent `nextCursor` where the old client
read `next_cursor`. Restoring the original key let that client fetch the
second page. The check covered that search and client version only.

<!-- rightmemory:example:end -->
