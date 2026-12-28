#!/usr/bin/env bash
# prepare.sh <python> <here> <src>
set -euo pipefail
PY=$1; HERE=$2; SRC=$3; rm -rf "$SRC"; mkdir -p "$SRC"/{inbox,exports/{chatgpt,claude,discord,substack},removed,uploads,mcp-ingest}
"$PY" "$HERE/corpus.py" "$SRC/inbox"; "$PY" "$HERE/make_files.py" "$SRC/kinds"
K="$SRC/kinds"
for k in ${SMALL:+docx pdf-scan xlsx pptx png code-py} ${SMALL:-docx pdf-text pdf-scan pdf-scan-2p xlsx csv pptx png rtf html txt code-py code-go tif generic-log}; do [ "$k" = 1 ] && continue; cp "$K/$k"/* "$SRC/inbox/"; done
cp "$K/chatgpt-json/"* "$SRC/exports/chatgpt/"; cp "$K/claude-zip/"* "$SRC/exports/claude/data-2026-10.zip"; cp "$K/claude-zip/"* "$SRC/exports/claude/data-2026-12.zip"; cp -R "$K/discord-package-dir/"* "$SRC/exports/discord/"; cp "$K/discord-exporter-json/"* "$K/discord-exporter-html/"* "$SRC/exports/discord/"; cp -R "$K/substack-dir/"* "$SRC/exports/substack/"
printf -- '---\ndate: 2026-12-01\n---\n# Kept page\n\nDear diary, this page stays.\n' > "$SRC/removed/kept.md"; printf -- '---\ndate: 2026-12-02\n---\n# Gone page\n\nDear diary, this page will be deleted tomorrow.\n' > "$SRC/removed/gone.md"
cp "$SRC/inbox/journal/"garden-* "$SRC/inbox/notes/"{morning-sit,finish-the-book,slow-reading,portland,nobody-becomes-alone,freq-f1,freq-f8}.md "$SRC/inbox/essays/on-being-alone.md" "$SRC/mcp-ingest/"
for k in md docx pdf-text pdf-scan pdf-scan-2p html htm txt rtf xlsx csv pptx png jpg jpeg gif bmp tiff webp code-py generic-log generic-org chatgpt-zip chatgpt-json claude-zip claude-json claude-creek-shape discord-package-zip discord-exporter-json discord-exporter-html substack-zip code-ts; do
  for f in "$K/$k"/*; do cp "$f" "$SRC/uploads/$k--$(basename "$f")"; done; done
# The same thought in a private page and, four months later, in a published post.
cat > "$SRC/inbox/journal/letting-the-well-fill.md" <<'N'
---
date: 2026-04-20
---
# Letting the well fill

Dear diary. I used to think that a dry week meant I had nothing left to say. Now I think the well is filling. I stop hauling the bucket, I sit beside it, and I trust the water to rise in its own time. Rest is not the opposite of the work. Rest is where the work comes from.
N
printf '171234599.letting-the-well-fill,2026-09-10T10:00:00.000Z,true,,,newsletter,everyone,Letting the well fill,On rest,\n' >> "$SRC/exports/substack/posts.csv"
printf '<h2>Letting the well fill</h2><p>I used to think a dry week meant that I had nothing left to say. Now I think the well is filling. I stop hauling the bucket, I sit beside it, and I trust the water to rise in its own time. Rest is not the opposite of work. Rest is where the work comes from.</p>\n' > "$SRC/exports/substack/posts/171234599.letting-the-well-fill.html"
