import asyncio
import os
import re
import stat
from pathlib import Path
from typing import Any

from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import StringToolOutput, ToolError, ToolRunOptions
from pydantic import BaseModel, Field

from ymir.common.utils import get_absolute_path
from ymir.common.validators import NonEmptyString
from ymir.tools.base import CloneableTool as Tool
from ymir.tools.base import file_lock

# Bounds on what the run-file readers return in one call
RUN_FILE_MAX_LINE_CHARS = 2000
RUN_FILE_MAX_MATCHES = 200


class CreateToolInput(BaseModel):
    file: Path = Field(description="Path to a file to create")
    content: str = Field(description="Content to write to the new file")


class CreateTool(Tool[CreateToolInput, ToolRunOptions, StringToolOutput]):
    name = "create"
    timeout = 30
    description = """
    Creates a new file with the specified content.
    """
    input_schema = CreateToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: CreateToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        file_path = get_absolute_path(tool_input.file, self)
        try:
            async with file_lock(file_path):
                await asyncio.to_thread(file_path.write_text, tool_input.content)
        except Exception as e:
            raise ToolError(f"Failed to create file: {e}") from e
        return StringToolOutput(result=f"Successfully created {file_path} with the specified text")


class ViewToolInput(BaseModel):
    path: Path = Field(description="Path to a file or directory to view")
    offset: int | None = Field(
        description="For text files only: 0-based line number to start viewing from",
        ge=0,
        default=None,
    )
    limit: int | None = Field(
        description=(
            "For text files only: Maximum number of lines to view (default: 1000). "
            "For files longer than 1000 lines, use with `offset` to paginate: "
            "offset=0 for lines 0-999, offset=1000 for lines 1000-1999, etc."
        ),
        gt=0,
        default=1000,
        le=1000,
    )


class ViewTool(Tool[ViewToolInput, ToolRunOptions, StringToolOutput]):
    name = "view"
    timeout = 30
    description = """
    Outputs the contents of a file or lists the contents of a directory.
    For text files, returns up to 1000 lines. Use `offset` and `limit` to paginate large text files.
    """
    input_schema = ViewToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ViewToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        path = get_absolute_path(tool_input.path, self)
        try:
            if path.is_file():
                async with file_lock(path):
                    content = await asyncio.to_thread(path.read_text)
                lines = content.splitlines(keepends=True)
                start = tool_input.offset
                end = None
                if tool_input.limit is not None:
                    end = (start or 0) + tool_input.limit
                return StringToolOutput(result="".join(lines[start:end]))
            return StringToolOutput(result="\n".join(e.name for e in path.iterdir()) + "\n")
        except Exception as e:
            raise ToolError(f"Failed to view path: {e}") from e


class InsertToolInput(BaseModel):
    file: Path = Field(description="Path to a file to edit")
    line: int = Field(description="Line number after which to insert the text (0 for beginning of file)")
    new_string: str = Field(description="Text to insert")


class InsertTool(Tool[InsertToolInput, ToolRunOptions, StringToolOutput]):
    name = "insert"
    timeout = 30
    description = "Inserts the specified text at a specific location in a file."
    input_schema = InsertToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: InsertToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        file_path = get_absolute_path(tool_input.file, self)
        try:
            async with file_lock(file_path):
                lines = (await asyncio.to_thread(file_path.read_text)).splitlines(keepends=True)
                lines.insert(tool_input.line, tool_input.new_string + "\n")
                await asyncio.to_thread(file_path.write_text, "".join(lines))
        except Exception as e:
            raise ToolError(f"Failed to insert text: {e}") from e
        return StringToolOutput(result=f"Successfully inserted the specified text into {file_path}")


class InsertAfterSubstringToolInput(BaseModel):
    file: Path = Field(description="Path to a file to edit")
    insert_after_substring: NonEmptyString = Field(description="Substring to insert the text after")
    new_string: NonEmptyString = Field(description="Text to insert")


class InsertAfterSubstringTool(Tool[InsertAfterSubstringToolInput, ToolRunOptions, StringToolOutput]):
    name = "insert_after_substring"
    timeout = 30
    description = """
    Inserts the provided text `new_string` on a new line after the first
    occurrence of the specified substring `insert_after_substring`. The insertion
    happens only once.
    """
    input_schema = InsertAfterSubstringToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: InsertAfterSubstringToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        file_path = get_absolute_path(tool_input.file, self)
        try:
            async with file_lock(file_path):
                content = await asyncio.to_thread(file_path.read_text)
                if tool_input.insert_after_substring not in content:
                    raise ToolError("No insertion was done because the specified substring wasn't present")
                await asyncio.to_thread(
                    file_path.write_text,
                    content.replace(
                        tool_input.insert_after_substring,
                        tool_input.insert_after_substring + "\n" + tool_input.new_string,
                        1,  # Replace only the first occurrence, 'count' kw introduced in Python 3.13
                    ),
                )
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"Failed to insert text: {e}") from e
        return StringToolOutput(result=f"Successfully inserted the specified text into {file_path}")


class StrReplaceToolInput(BaseModel):
    file: Path = Field(description="Path to a file to edit")
    old_string: str = Field(description="The exact literal text to replace")
    new_string: str = Field(description="New text to insert in place of the old text")


class StrReplaceTool(Tool[StrReplaceToolInput, ToolRunOptions, StringToolOutput]):
    name = "str_replace"
    timeout = 30
    description = """
    Replaces a specific string in the specified file with a new string.

    CRITICAL: The `old_string` argument must uniquely identify the single instance to change.
    It should include at least 3 lines of context before and after the target text,
    matching whitespace and indentation precisely.
    """
    input_schema = StrReplaceToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: StrReplaceToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        file_path = get_absolute_path(tool_input.file, self)
        try:
            async with file_lock(file_path):
                content = await asyncio.to_thread(file_path.read_text)
                if (count := content.count(tool_input.old_string)) == 0:
                    raise ToolError(
                        "No replacement was done because the specified text to replace wasn't present"
                    )
                if count > 1:
                    raise ToolError(
                        "No replacement was done because the specified text is not unique."
                        "Please provide more context!"
                    )
                await asyncio.to_thread(
                    file_path.write_text,
                    content.replace(tool_input.old_string, tool_input.new_string),
                )
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"Failed to replace text: {e}") from e
        return StringToolOutput(result=f"Successfully replaced the specified text in {file_path}")


class SearchTextToolInput(BaseModel):
    file: Path = Field(description="Path to a file to search in")
    pattern: str = Field(description="Regular expression pattern to search for")


class SearchTextTool(Tool[SearchTextToolInput, ToolRunOptions, StringToolOutput]):
    name = "search_text"
    timeout = 30
    description = """
    Search for a specific regex pattern in the specified file. Returns lines matching the pattern
    along with their line numbers. Line numbers are 1-indexed.
    """
    input_schema = SearchTextToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SearchTextToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        file_path = get_absolute_path(tool_input.file, self)
        try:
            pattern = re.compile(tool_input.pattern)
            async with file_lock(file_path):
                content = await asyncio.to_thread(file_path.read_text)
            result = [
                f"{num + 1}:{line}"
                for num, line in enumerate(content.splitlines(keepends=True))
                if pattern.search(line)
            ]
            if not result:
                raise ToolError("No matches found")
            return StringToolOutput(result="".join(result))
        except re.error as e:
            raise ToolError(f"Invalid regular expression: {e}") from e
        except ToolError:
            raise
        except Exception as e:
            raise ToolError(f"Failed to search text: {e}") from e


class RunFileRegistry:
    """Files one agent run saved itself, addressed by opaque IDs.

    Readers built on this never take a path from the model: only files registered here, regular files
    inside ``root`` and not symlinks, can be read. Untrusted text in those files can therefore not steer
    the reader to anything else on the filesystem (mounted credentials, the working tree)."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve(strict=True)
        self._files: dict[str, Path] = {}

    def register(self, path: Path) -> str:
        """Register a file this run wrote and return its ID. Raises ValueError for anything that is not a
        regular, non-symlink file inside the root."""
        resolved = self._checked(path)
        file_id = f"file-{len(self._files) + 1}"
        self._files[file_id] = resolved
        return file_id

    def _checked(self, path: Path) -> Path:
        if path.is_symlink():
            raise ValueError(f"{path} is a symlink")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(self.root):
            raise ValueError(f"{path} is outside {self.root}")
        if not resolved.is_file():
            raise ValueError(f"{path} is not a regular file")
        return resolved

    def read_text(self, file_id: str) -> str:
        """Text of a registered file. Re-checks the file at read time, and opens it without following a
        symlink, so a file replaced after registration is refused."""
        path = self._files.get(file_id)
        if path is None:
            raise ToolError(f"Unknown file id {file_id!r}; use only the file ids given in the prompt")
        try:
            if self._checked(path) != path:
                raise ValueError(f"{path} changed after it was registered")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise ValueError(f"{path} is not a regular file")
                return file.read().decode("utf-8", errors="replace")
        except (OSError, ValueError) as e:
            raise ToolError(f"Can not read file {file_id!r}: {e}") from e


class ViewRunFileToolInput(BaseModel):
    file_id: str = Field(description="ID of a file listed in the prompt (e.g. file-1)")
    offset: int | None = Field(description="0-based line number to start viewing from", ge=0, default=None)
    limit: int = Field(
        description="Maximum number of lines to view (default and maximum: 1000); paginate with offset",
        gt=0,
        default=1000,
        le=1000,
    )


class ViewRunFileTool(Tool[ViewRunFileToolInput, ToolRunOptions, StringToolOutput]):
    name = "view_run_file"
    timeout = 30
    description = """
    Outputs lines of one of the files this run downloaded, by its file ID from the prompt. Returns up to
    1000 lines; use `offset` and `limit` to paginate. No other file can be read.
    """
    input_schema = ViewRunFileToolInput

    def __init__(
        self, options: dict[str, Any] | None = None, registry: RunFileRegistry | None = None
    ) -> None:
        super().__init__(options=options)
        if registry is None:
            raise ValueError("ViewRunFileTool needs the run's file registry")
        self._registry = registry

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ViewRunFileToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        content = await asyncio.to_thread(self._registry.read_text, tool_input.file_id)
        start = tool_input.offset or 0
        lines = content.splitlines(keepends=True)[start : start + tool_input.limit]
        return StringToolOutput(result="".join(line[:RUN_FILE_MAX_LINE_CHARS] for line in lines))


class SearchRunFileToolInput(BaseModel):
    file_id: str = Field(description="ID of a file listed in the prompt (e.g. file-1)")
    pattern: str = Field(description="Regular expression pattern to search for")


class SearchRunFileTool(Tool[SearchRunFileToolInput, ToolRunOptions, StringToolOutput]):
    name = "search_run_file"
    timeout = 30
    description = """
    Search one of the files this run downloaded, by its file ID from the prompt, for a regex pattern.
    Returns matching lines with their 1-indexed line numbers. No other file can be searched.
    """
    input_schema = SearchRunFileToolInput

    def __init__(
        self, options: dict[str, Any] | None = None, registry: RunFileRegistry | None = None
    ) -> None:
        super().__init__(options=options)
        if registry is None:
            raise ValueError("SearchRunFileTool needs the run's file registry")
        self._registry = registry

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "text", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SearchRunFileToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        try:
            pattern = re.compile(tool_input.pattern)
        except re.error as e:
            raise ToolError(f"Invalid regular expression: {e}") from e
        content = await asyncio.to_thread(self._registry.read_text, tool_input.file_id)
        result = [
            f"{num + 1}:{line[:RUN_FILE_MAX_LINE_CHARS]}"
            for num, line in enumerate(content.splitlines(keepends=True))
            if pattern.search(line)
        ]
        if not result:
            raise ToolError("No matches found")
        omitted = len(result) - RUN_FILE_MAX_MATCHES
        text = "".join(result[:RUN_FILE_MAX_MATCHES])
        if omitted > 0:
            text += f"... {omitted} more matching lines omitted; use a narrower pattern\n"
        return StringToolOutput(result=text)
