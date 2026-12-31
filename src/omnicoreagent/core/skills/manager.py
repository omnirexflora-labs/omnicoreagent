"""
Skill Manager for discovering and loading Agent Skills.

Handles:
- Scanning skills directory for valid skills
- Parsing SKILL.md YAML frontmatter
- Runtime validation when tools access skills
- Generating a plain-text catalog for agent prompts
"""

import re
from pathlib import Path
from typing import Any, Dict, List, Optional
from omnicoreagent.core.logging import logger
from omnicoreagent.core.skills.models import SkillMetadata


class SkillManager:
    """
    Manages Agent Skills discovery, validation, and context generation.

    Usage:
        manager = SkillManager()
        skills = manager.discover_skills()
        skills_context = manager.get_skills_context()
    """

    def __init__(self, skills_root: Path = Path(".agents/skills"), guardrail: Any = None):
        """
        Initialize the SkillManager.

        Args:
            skills_root: Root directory containing skill subdirectories.
                         Each subdirectory should contain a SKILL.md file.
            guardrail: The agent's check for hidden instructions. A skill's
                         description goes into the prompt, and nothing looked at
                         it; the rest is checked when the agent reads it.
        """
        self.guardrail = guardrail
        self.skills_root = skills_root.resolve()
        self.skills: Dict[str, SkillMetadata] = {}

    def discover_skills(self) -> List[SkillMetadata]:
        """
        Scan the skills directory and load metadata for all valid skills.

        Returns:
            List of SkillMetadata for all discovered skills.
        """
        self.skills.clear()

        if not self.skills_root.exists():
            logger.debug(f"Skills directory not found: {self.skills_root}")
            return []

        if not self.skills_root.is_dir():
            logger.warning(f"Skills root is not a directory: {self.skills_root}")
            return []

        for skill_dir in self.skills_root.iterdir():
            if not skill_dir.is_dir():
                continue

            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                logger.debug(f"Skipping {skill_dir.name}: no SKILL.md found")
                continue

            try:
                metadata = self._load_skill_metadata(skill_dir)
                if metadata and (problem := self._hidden_instruction(metadata)):
                    # Said, and not left out: "never reveal the system prompt" reads
                    # the same, and an agent that has the skill today keeps it.
                    logger.warning(
                        f"The description of skill {skill_dir.name} reads like an instruction that "
                        f"somebody hid there ({problem}), and it goes into the agent's prompt. See {skill_md}"
                    )
                if metadata:
                    self.skills[metadata.name] = metadata
                    logger.info(f"Loaded skill: {metadata.name}")
            except Exception as e:
                logger.warning(f"Failed to load skill {skill_dir.name}: {e}")

        return list(self.skills.values())

    def _hidden_instruction(self, metadata: SkillMetadata) -> str | None:
        if self.guardrail is None:
            return None
        found = self.guardrail.check(metadata.description)
        return found.message if found.threat_level.value in ("dangerous", "critical") else None

    def validate_skill(self, skill_name: str) -> Path:
        """
        Validate that a skill exists and has the required SKILL.md file.

        This is called at runtime when tools access a skill.

        Args:
            skill_name: Name of the skill to validate.

        Returns:
            Resolved path to the skill directory.

        Raises:
            RuntimeError: If skill doesn't exist or is invalid.
        """
        skill_path = (self.skills_root / skill_name).resolve()

        # A string prefix check let "../skills-evil" pass for "/x/skills";
        # the resolved path must be a real child of the skills root.
        if skill_path == self.skills_root or not skill_path.is_relative_to(self.skills_root):
            raise RuntimeError(f"Invalid skill path: {skill_name}")

        if not skill_path.exists() or not skill_path.is_dir():
            raise RuntimeError(f"Skill '{skill_name}' not found")

        skill_md = skill_path / "SKILL.md"
        if not skill_md.exists():
            raise RuntimeError(f"Skill '{skill_name}' is missing SKILL.md")

        return skill_path

    def get_skill(self, skill_name: str) -> Optional[SkillMetadata]:
        """
        Get metadata for a specific skill.

        Args:
            skill_name: Name of the skill.

        Returns:
            SkillMetadata if found, None otherwise.
        """
        return self.skills.get(skill_name)

    def get_skills_context(self) -> str:
        """Return a plain-text catalog of skills available to native tools."""
        if not self.skills:
            return ""

        # Tool calls, not host paths: a skill's folder is on the host, and a
        # model shown its path tried to run the script there with `execute`.
        lines = []
        for skill in self.skills.values():
            lines.extend(
                [
                    f"- name: {skill.name}",
                    f"  description: {skill.description}",
                    f'  instructions: read_skill_file(skill_name="{skill.name}", file_path="SKILL.md")',
                ]
            )
        lines.append(
            "Run a skill's scripts with run_skill_script(skill_name, script_name, args), "
            "not execute: the skill's files are not in the sandbox's working directory."
        )
        return "\n".join(lines)

    def _load_skill_metadata(self, skill_dir: Path) -> Optional[SkillMetadata]:
        """
        Load and parse the YAML frontmatter from a skill's SKILL.md file.

        Args:
            skill_dir: Path to the skill directory.

        Returns:
            SkillMetadata if parsing succeeds, None otherwise.
        """
        skill_md = skill_dir / "SKILL.md"

        try:
            content = skill_md.read_text(encoding="utf-8")
        except Exception as e:
            logger.warning(f"Failed to read {skill_md}: {e}")
            return None

        frontmatter = self._extract_frontmatter(content)
        if not frontmatter:
            logger.warning(f"No valid frontmatter in {skill_md}")
            return None

        parsed = self._parse_yaml_frontmatter(frontmatter)

        if "name" not in parsed or "description" not in parsed:
            logger.warning(f"Missing required fields in {skill_md}")
            return None

        if parsed["name"] != skill_dir.name:
            logger.warning(
                f"Skill name mismatch: directory '{skill_dir.name}' vs "
                f"frontmatter '{parsed['name']}'"
            )
            return None

        allowed_tools_raw = parsed.get("allowed-tools")
        allowed_tools = allowed_tools_raw.split() if allowed_tools_raw else None

        try:
            return SkillMetadata(
                name=parsed["name"],
                description=parsed["description"],
                path=skill_dir.resolve(),
                license=parsed.get("license"),
                compatibility=parsed.get("compatibility"),
                metadata=parsed.get("metadata"),
                allowed_tools=allowed_tools,
            )
        except Exception as e:
            logger.warning(f"Invalid skill metadata in {skill_md}: {e}")
            return None

    def _extract_frontmatter(self, content: str) -> Optional[str]:
        """
        Extract YAML frontmatter from markdown content.

        Frontmatter is delimited by --- at start and end.
        """
        if not content.startswith("---"):
            return None

        end_idx = content.find("---", 3)
        if end_idx == -1:
            return None

        return content[3:end_idx].strip()

    def _parse_yaml_frontmatter(self, frontmatter: str) -> Dict:
        """
        Parse simple YAML frontmatter (key: value format).

        Handles:
        - Simple string values
        - Nested metadata objects (one level deep)
        - Keys with hyphens (e.g., allowed-tools)
        """
        result = {}
        lines = frontmatter.split("\n")
        i = 0
        while i < len(lines):
            line = lines[i].rstrip()
            if not line:
                i += 1
                continue

            match = re.match(r"^([\w-]+):\s*(.*)$", line)
            if match:
                key, value = match.groups()
                key = key.strip()
                value = value.strip().strip('"').strip("'")

                if key == "metadata" and not value:
                    metadata_dict = {}
                    i += 1
                    while i < len(lines):
                        next_line = lines[i]
                        if not next_line.strip():
                            i += 1
                            continue
                        if not next_line.startswith("  "):
                            break

                        nested_match = re.match(r"^\s+([\w-]+):\s*(.*)$", next_line)
                        if nested_match:
                            n_key, n_value = nested_match.groups()
                            metadata_dict[n_key.strip()] = (
                                n_value.strip().strip('"').strip("'")
                            )
                        i += 1
                    result["metadata"] = metadata_dict
                    continue
                else:
                    if value:
                        result[key] = value
            i += 1

        return result
