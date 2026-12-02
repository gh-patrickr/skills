#!/usr/bin/env bash
# Idempotently create or repair the shared ~/.venvs/solidcraft-3dp domain venv.
# Uses pinned, battle-tested open-source mesh & FEA libraries via uv.
set -euo pipefail

VENV_DIR="${SOLIDCRAFT_3DP_VENV:-$HOME/.venvs/solidcraft-3dp}"
PY="$VENV_DIR/bin/python"

if [[ -x "$PY" ]] && "$PY" -c "import gmsh, skfem, meshio, trimesh, manifold3d, shapely, scipy, numpy, rtree, matplotlib" 2>/dev/null; then
  echo "solidcraft-3dp venv OK: $VENV_DIR"
  exit 0
fi

if ! command -v uv >/dev/null 2>&1; then
  echo "error: uv is required to bootstrap $VENV_DIR (install: https://docs.astral.sh/uv/)" >&2
  exit 1
fi

echo "Bootstrapping $VENV_DIR (Python 3.12)..."
uv venv --python 3.12 "$VENV_DIR"
VIRTUAL_ENV="$VENV_DIR" uv pip install \
  "gmsh>=4.13,<5" \
  "scikit-fem>=11,<13" \
  "meshio>=5.3,<6" \
  "trimesh>=4.6,<6" \
  "manifold3d>=3.0,<4" \
  "shapely>=2.0,<3" \
  "scipy>=1.14,<2" \
  "numpy>=2.0,<3" \
  "rtree>=1.3,<2" \
  "matplotlib>=3.9,<4" \
  "Pillow>=10.0,<14"

"$PY" -c "import gmsh, skfem, meshio, trimesh, manifold3d, shapely, scipy, numpy, rtree, matplotlib; print('solidcraft-3dp venv ready:', '$VENV_DIR')"
