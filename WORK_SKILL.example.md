<!-- rightmemory:example:start -->

> Fictional skill. Give each real skill its own directory under `learning/skills/`.
> During Update or Maintain, remove this block and both markers once
> real entries of the same kind can serve as examples.

# Check a paginated API change against a cached client

Use this when a browser may keep an older client after an API rollout.
Choose a stable test dataset that spans at least two pages, with a known
record just past the first page. Use a deterministic sort.

1. Run the previous client against the previous API. Record the ordered ids
   on both pages and the request that loads the second page.
2. Keep the client, query and data fixed. Switch only the API to the proposed
   version. Check that the client requests the second page and displays the
   same ids in order, without gaps or duplicates.
3. If the client never sends the next request, compare the cursor field name,
   value and nesting in the first responses. If it sends the request but
   repeats a page, compare the outgoing cursor and the server's sort order.
4. Check the final page too. The client should stop without requesting the
   first page again.

Report the version pairs exercised. If client-first rollout is also possible,
check the new client against the previous API before recommending that order.

<!-- rightmemory:example:end -->
