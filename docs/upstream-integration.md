# Upstream 4.33 integration plan

Fork base `81a520a3`, including the forwarder fix from PR #8 in the integration
branch. Upstream parent `3e1baf7a3d63b8efd90c590c37e0d9bf5260074f`. This is a
selective merge. Keep the fork version and lock until a separate release review.
Preserve the merge parents. Deferred changes will no longer appear in a normal
upstream diff. Inspect each recorded SHA with `git show` and port it separately.

## Compatibility follow-up

The configuration table now supplies the environment and CLI parsers, including
the fork's hidden-window option. The login input model and framed JSON codec
are available for validation only. This branch starts no login relay, adds no
chat login tool and changes no HTTP authorization policy. Installer logs
redact URLs even when the scheme starts inside an incomplete terminal escape.

The selector register records legacy dependencies by exact file, symbol, value
and count. Any new occurrence or changed value must pass review. Prefer replacing
these dependencies with structural selectors when equivalent DOM evidence is
available. Exercise wrong targets and ambiguous menus before removing a fallback.

## Rollout and acceptance tests

1. **Current branch.** Resume bounded job scans (revisiting the earlier skip
   `2385bbbb`), recognize collection URLs, retire tabs under the browser lease,
   preserve cancellation, and match modern Connect actions and profile cards.
   Treat page text as data. Keep explicit write confirmation, quotas, deduplication
   and uncertain-delivery handling. Test wrong identities, sidebar actions,
   ambiguous links, delayed navigation, concurrent calls and offset boundaries.
   Compare generated tool schemas and policy traces against the fork base.
   Require a clean full suite and review before merging. No live sends in CI.
2. **Read pilot.** First test slow feeds against expired sessions and real
   challenges in fixtures. Then paginate saved jobs with duplicate, missing,
   repeated and last-page fixtures under the existing time budget. Add scroll
   limits for companies only after measuring extra requests and truncation.
   Check post links against canonical post IDs. Roll out one capability per PR
   with a read-only smoke test on an authorized session and a revert path.
3. **Test and dependency review.** Keep the config and login property tests
   in the full matrix. Verify fake-clock tests still exercise
   deadlines. Refresh the lock separately and run the locked and newest supported
   SDK suites, daemon election, synthetic Chromium and generated-doc checks.
   Revert the dependency PR if the results diverge.
4. **Write review.** Consider saving a job first. Require preview, explicit
   confirmation, exact job identity, duplicate suppression and read-back.
   Test stale pages, timeout after click and uncertain outcomes without retry.
   Keep archive, unsave and bulk dismissal disabled until each passes those tests.
   Evaluate the debug hold only in an isolated test session. Never enable writes
   as a side effect of search. Retain the fork's note checks and approval policy.

Release workflows, registry publishing, sponsor panels and upstream-specific
documentation remain out of scope. Roll back a failed pilot by reverting that
feature commit and checking the previous contracts before restarting the worker.

## Incoming commits

| Commit | Disposition | Upstream subject |
| --- | --- | --- |
| `3e1baf7a` | Excluded | docs(agents): Prefer the native install over Docker (#1666) |
| `8f12c5ce` | Dependency review | chore(deps): Lock file maintenance (#1606) |
| `184daa94` | Excluded | docs(readme): Link sponsors directly, not via golink (#1658) |
| `c06aa9a7` | Test review | test(daemon): Bound the upgrade gap, not the startup (#1655) |
| `0a5f403e` | Test review | test(daemon): Keep the read timeout clock private (#1649) |
| `fa4edaf8` | Test review | test(daemon): Run the aborted-start election on a fake clock (#1648) |
| `f5262ec7` | Excluded | chore(release): Bump version to 4.33.0 (#1651) |
| `213ef5b0` | Excluded | docs(readme): Name setup headings after client and task (#1650) |
| `f6a9db7f` | Excluded | docs(readme): Name the clients and show example prompts (#1640) |
| `582cc127` | Excluded | ci(release): Publish server.json to the MCP Registry (#1641) |
| `8a20ad78` | Excluded | ci(review): Run Comb on /review comments (#1647) |
| `b5234a32` | Fork policy retained | fix(server): Drop the approval rule for connection requests (#1642) |
| `85400af5` | Excluded | docs(contributing): Correct the Chromium download size (#1643) |
| `ebabb69f` | Excluded | fix(login): Point the sign-in guide at Docker setup (#1639) |
| `58ea342d` | Ported | fix(connection): Recognize modern Connect links (#1619) |
| `b5a980ee` | Excluded | docs(readme): Put Unipile back on top of the sponsors (#1638) |
| `fbe9e834` | Read pilot | feat(company): Add max_scrolls to get_company_employees (#1607) |
| `ffa1035f` | Ported | fix(jobs): Accept a job id from a job collections link (#1609) |
| `10327c22` | Write review | feat(jobs): Dismiss known jobs inside search_jobs (#1627) |
| `d7f202aa` | Write review | feat(debug): Add a switch that holds message sends (#1629) |
| `40e06dae` | Dependency review | chore(deps): update stickerdaniel/post-no-bills action to v4.1.3 (#1626) |
| `80280550` | Read pilot | fix(jobs): Read every page of the job tracker (#1624) |
| `8502d544` | Write review | feat(jobs): Add unsave_job and archive_job tools (#1623) |
| `e571dcd4` | Excluded | chore(skills): Use the latest sosie release (#1622) |
| `aeeaa18b` | Excluded | chore(skills): Preview PR feedback before posting (#1620) |
| `106f4a55` | Test review | test(login): Control time in the grant expiry test (#1621) |
| `7f33cae6` | Ported | fix(server): Mark LinkedIn text as content, not orders (#1618) |
| `081bdcab` | Dependency review | chore(deps): update stickerdaniel/post-no-bills action to v4.1.2 (#1602) |
| `2ad3991e` | Ported | test(browser): Check tab closure per call (#1604) |
| `c788aefd` | Excluded | docs(readme): Remove the Cadenza coupon (#1603) |
| `061ef0c3` | Excluded | docs(readme): Remove the LinkupAPI sponsor (#1599) |
| `db991498` | Read pilot | feat(company): Add max_scrolls to get_company_profile (#1595) |
| `0ab4ac85` | Fork policy retained | fix(person): Refuse blank or control-character invite notes (#1594) |
| `36184384` | Excluded | docs(agents): Move the release process into a skill (#1590) |
| `be193c6b` | Excluded | docs(agents): Approve the release deployments (#1589) |
| `06636437` | Excluded | chore(release): Bump version to 4.32.0 (#1588) |
| `7748dd7e` | Ported | fix(browser): Renew the tab after every tool call (#1583) |
| `c969e61b` | Ported | fix(messaging): Find the top card around a bare section (#1586) |
| `22c99381` | Ported | fix(browser): Report a cancel during a failed start (#1585) |
| `f899484d` | Read pilot | fix(auth): Keep the session when the feed loads slowly (#1587) |
| `8628cbe6` | Dependency review | chore(deps): lock file maintenance (#1574) |
| `88ad2b53` | Write review | feat(jobs): Add save_job tool (#1580) |
| `63a99b56` | Dependency review | chore(deps): update ci dependencies (#1573) |
| `c31c4c2b` | Read pilot | fix(posts): Capture post permalinks on posts pages (#1579) |
