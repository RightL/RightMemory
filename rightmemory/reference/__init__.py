from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import Literal


ReferenceName = Literal[
    "schema",
    "memory",
    "guidance",
    "work-skills",
    "pursuit",
    "agent-correction",
    "edit-correction",
    "shared-view",
    "retrieve-contract",
    "memory-example",
    "pursuit-example",
    "guidance-example",
    "experience-example",
    "skill-example",
]

REFERENCE_FILES: dict[ReferenceName, str] = {
    "schema": "rightmemory-schema.md",
    "memory": "MEMORY_RULES.md",
    "guidance": "AGENT_GUIDANCE_RULES.md",
    "work-skills": "WORK_SKILLS_RULES.md",
    "pursuit": "PURSUIT_RULES.md",
    "agent-correction": "AGENT_CORRECTION_MEMORY_RULES.md",
    "edit-correction": "RIGHTMEMORY_EDIT_CORRECTION_RULES.md",
    "shared-view": "SHARED_VIEW_RULES.md",
    "retrieve-contract": "RETRIEVE_CONTRACT.md",
}

EXAMPLE_FILES: dict[ReferenceName, str] = {
    "memory-example": "MEMORY.example.md",
    "pursuit-example": "PURSUITS.example.md",
    "guidance-example": "AGENT_GUIDANCE.example.md",
    "experience-example": "WORK_EXPERIENCE.example.md",
    "skill-example": "WORK_SKILL.example.md",
}


def read_reference(name: ReferenceName) -> str:
    filename = EXAMPLE_FILES.get(name)
    if filename is not None:
        # Top-level example files are packaged alongside rightmemory/__init__.py.
        example = resources.files("rightmemory").joinpath(filename)
        if not example.is_file():
            example = Path(__file__).resolve().parents[2] / filename
        return example.read_text(encoding="utf-8")
    return resources.files(__package__).joinpath(REFERENCE_FILES[name]).read_text(encoding="utf-8")
