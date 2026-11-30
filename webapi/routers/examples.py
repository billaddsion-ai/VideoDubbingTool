from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from videodub.director_examples import (
    DirectorExampleError,
    load_example,
    load_examples_index,
)

router = APIRouter(prefix="/api/director-examples", tags=["director-examples"])


@router.get("")
def list_director_examples() -> dict[str, Any]:
    return load_examples_index()


@router.get("/{example_id}")
def get_director_example(example_id: str) -> dict[str, Any]:
    try:
        return load_example(example_id)
    except DirectorExampleError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
