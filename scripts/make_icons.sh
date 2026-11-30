#!/bin/sh
# Make the PNG app icons from the SVG sources in news_digest/web/static/icons/ (run from the repo root).
# Needs ImageMagick (`convert`). The PNGs are committed, so this runs only when an SVG changes.
#   icon.svg       rounded tile: icon-192.png, icon-512.png (manifest, purpose "any"), favicon-32.png
#   icon-full.svg  full-bleed tile: icon-maskable-512.png (manifest, purpose "maskable"), apple-touch-icon.png
set -eu
cd news_digest/web/static/icons
png() {
  # $1 source SVG, $2 size, $3 output. 8-bit RGBA, no metadata, so the same SVG gives the same bytes.
  convert -background none -density 96 "$1" -resize "$2x$2" -depth 8 -strip \
    -define png:exclude-chunks=date,time "PNG32:$3"
}
png icon.svg 192 icon-192.png
png icon.svg 512 icon-512.png
png icon.svg 32 favicon-32.png
png icon-full.svg 512 icon-maskable-512.png
png icon-full.svg 180 apple-touch-icon.png
