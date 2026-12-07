# Knowledge-base format

Sherlock answers from a site's knowledge base: one SQLite file,
`kb.sqlite3`, built and published by the site. Sherlock never builds it and
doesn't care how it was built. This is what the file has to contain.

## Publishing

- Attach the file, named exactly `kb.sqlite3`, to a GitHub release in the
  repo named by `KB_REPO`.
- Sherlock reads GitHub's *latest* release (`releases/latest`), so drafts and
  pre-releases are never picked up. If the latest release has no
  `kb.sqlite3`, Sherlock keeps the copy it has.
- Sherlock checks at most once an hour (`KB_REFRESH_INTERVAL_SECONDS`) and
  downloads only when the tag has changed. Publish a new release rather than
  replacing the asset of an existing one.
- The release tag is the KB's version: the audit log records it with every
  answer, so a wrong answer can be traced to the build it came from.

## Tables

### `pages`: what search reads

An FTS5 virtual table, one row per page or page section:

```sql
CREATE VIRTUAL TABLE pages USING fts5(
    title, content, source, reference UNINDEXED, tier UNINDEXED, edited UNINDEXED
);
```

| Column | Required | Contents |
|---|---|---|
| `title` | yes | Display title, searchable. Must be the **first** column. |
| `content` | yes | The text, searchable. Must be the **second** column: excerpts are cut from column 1. |
| `source` | yes | Where it came from, e.g. `mediawiki` or `git`; shown to the model. |
| `reference` | yes | The URL of the original, e.g. a wiki page or a GitHub blob URL. See below. |
| `tier` | no | `runbook`, `ops`, `reference` or `archive`. See below. `tier` and `edited` come together. |
| `edited` | no | Last edit date, `YYYY-MM-DD`, or empty. |

**`reference`** is how a page is opened again (`read_doc`) and what the
operator is linked to, so:

- It must be unique per row and stable from one build to the next.
- A section of a page carries the page URL plus `#anchor`. Asked for a
  reference without an anchor, Sherlock returns every row whose reference is
  that URL or starts with that URL followed by `#`, in row order, so insert a
  page's sections in reading order.

**`tier`** sets search order. Each step is searched only when the one before
found nothing:

| Tier | For | Searched |
|---|---|---|
| `runbook` | The current procedure for something | first, ranked above `ops` |
| `ops` | Current operations docs: repo docs, current wiki pages | first |
| `reference` | Older or non-operations pages | when nothing current matches |
| `archive` | Logs and records: what happened once, not how things work | when nothing else matches |

Rows with any other tier value are never returned. Without a `tier`
column, everything is searched together.

### `entities`: named systems

```sql
CREATE TABLE entities (name TEXT PRIMARY KEY, entity_type TEXT, aliases TEXT);
```

| Column | Contents |
|---|---|
| `name` | The canonical name of a service, host, database, naming scheme… |
| `entity_type` | Its kind, free text (`service`, `node`, `database`…); shown to the model |
| `aliases` | JSON array of other names for it, e.g. `["file converter"]` |

When a question names one of these, by name or alias (case doesn't matter),
Sherlock answers with it and its documents. Otherwise it gives the model the
whole list of names and kinds to pick from, so keep the list to real systems.

### `entity_docs`: which pages cover which name

```sql
CREATE TABLE entity_docs (entity_name TEXT, doc_title TEXT, relevance TEXT);
```

| Column | Contents |
|---|---|
| `entity_name` | An `entities.name` |
| `doc_title` | A `pages.title`, exactly |
| `relevance` | `primary` (the page is about this system) or `secondary` (mentions it) |

Primary documents are listed first. Pages in the `archive` tier are left out
of a name's documents unless they are all it has.

The table names are the builder's: Sherlock shows these to the model as
"known names" and never uses the word.

## Sanitize before publishing

The model reads whatever is in `content`. Sherlock redacts things that look
like credentials on the way out, but that is a backstop: keep secrets and
personal data out of the file itself.

## Checking a build

```bash
sqlite3 kb.sqlite3 "SELECT tier, count(*) FROM pages GROUP BY tier; SELECT count(*) FROM entities;"
sqlite3 kb.sqlite3 "SELECT count(*) FROM entity_docs WHERE doc_title NOT IN (SELECT title FROM pages)"
```

The second count should be 0: every linked document is a real page. A
mismatch between how the page titles and the links were built shows up
here as thousands.
