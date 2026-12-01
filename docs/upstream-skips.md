# Upstream commits deliberately not taken

Written by the fork's update automation. Each commit below is merged with
`-s ours`: it is an ancestor of the fork's main, so it does not come back,
but none of its changes are in the fork. To take one after all, cherry-pick
it and remove its line.

| Date | Commit | Title | Reason |
| --- | --- | --- | --- |
| 2026-11-08 | `8d8861a3bfb6` | feat(docker): Let the login viewer paste text (#1414) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `e00e74e6d9ca` | feat(session): Add a session status tool (#1392) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `aa9ee814456c` | feat(person): Add volunteering section (#1357) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `0ed4d80c5491` | fix(search): Filter people search by geo URN (#722) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `4bc291e37827` | feat(errors): Name a stable code on failed calls (#1390) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `c8c2a0daf1e3` | docs(readme): Drop the error code table (#1419) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `3043e66c72c2` | feat(messaging): Add archive_conversation tool (#1354) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `67453826ccc3` | feat(jobs): Add dismiss_job tool (#1326) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `b8922f39a010` | feat(jobs): Add get_easy_apply_form tool (#1343) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `d8a02a366793` | feat(messaging): Add reply_to_conversation tool (#1342) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `fbe81cece9ab` | test(jobs): Hold the dialog until the read is cancelled (#1443) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `c0cc8bd1df2b` | test(jobs): Keep a discarded Easy Apply dialog closed (#1441) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `b1f18e9371e7` | test(jobs): Expire the read deadline after Next (#1444) | resolver gave no verdict (exit 1) |
| 2026-11-08 | `7787ece951f6` | test(jobs): Cover the Easy Apply close shield (#1445) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `f3d3729bdc6d` | ci(release): Sync versions before merge (#1473) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `993143fa6ed7` | feat(tools): Load optional tools from a remote catalog (#1475) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `e28807237eab` | fix(tools): Refuse bad input before the browser (#1429) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `12cac13fa21f` | test(messaging): Drive send deadline stalls by clock (#1482) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `cc678dece6a1` | refactor(config): Declare each setting once in a table (#1484) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `f6c8966abbf6` | test(errors): Require a code on every tool error (#1485) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `8724f42066a4` | feat(search): Add connection_of to search_people (#1358) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `5de115efc314` | fix(references): Unwrap redirects without a trailing slash (#1491) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `ddcc26ae9343` | fix(references): Decode redirect targets once (#1498) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `b847cc6ed35f` | fix(config): Refuse unreadable trace and update settings (#1501) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `12a48afc9a65` | fix(references): Unwrap links behind /safety/go (#1504) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `61e2a6b0d630` | fix(references): Read job routes with one grammar (#1508) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `bd70fd8e5731` | test(daemon): Drive timing tests by events and clocks (#1535) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `c88a8da8788e` | feat(http)!: Require a bearer token beyond loopback (#1518) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `3863d378628d` | feat(login): Let the first login win (#1537) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `7dedf0e5f18a` | feat(login): Sign in to LinkedIn inside the chat (#1534) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `1b8134b5b1ed` | feat(tools): Confirm LinkedIn writes in the client (#1538) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `6c2dc3fc09e1` | fix(tools): Name write targets without URLs (#1539) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `2385bbbb9a8f` | feat(jobs): Resume search_jobs from an offset (#1521) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `e2eeaae2a1cc` | fix(messaging): Read search text after rows attach (#1526) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `23cc592c2755` | feat(messaging): Name the zone of message times (#1524) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `26d2dc4f44d7` | feat(feed): Add max_scrolls to get_feed (#1530) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `1e0a736694c8` | test(properties): Judge tool input before the browser (#1556) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `417773c24cd1` | fix(person): Load all skills with wheel scroll (#1562) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `0ba3979060c3` | feat(posts): Add chronological post sorting (#1507) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `e5d97bf94570` | chore(deps): Update ty to 0.0.112 (#1565) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `64965da6917a` | test(http-token): Fail only the token file's fstat (#1571) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `50fc533c9d48` | fix(config): Read choice options like their variables (#1570) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `94d46bbcfa45` | feat(jobs): Add submit_easy_apply tool (#1427) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `c698c8a35819` | fix(person): Wait for the main page's lazy cards (#1569) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `874b078b3e6e` | feat(jobs): Read and answer the redesigned Easy Apply dialog (#1577) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `532b049f52bb` | fix(messaging): Refuse a blank message search (#1576) | resolver gave no verdict (exit 1) |
| 2026-12-01 | `98eff4ce2d15` | chore(tools): Leave write approval to the client (#1581) | resolver gave no verdict (exit 1) |
