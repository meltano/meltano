"""Utilities to copy the output of a subprocess to other writers."""

from __future__ import annotations

import asyncio
import typing as t


class SubprocessOutputWriter(t.Protocol):
    """A basic interface suitable for use with `capture_subprocess_output`."""

    def writeline(self, line: str) -> None:
        """Write the provided line to an output.

        Args:
            line: String to write
        """


class TransformedStreamWriter(t.NamedTuple):
    """A stream writer that transforms each line before it writes it."""

    wrapped: asyncio.StreamWriter
    transform: t.Callable[[bytes], bytes]


async def _write_line_writer(
    writer: SubprocessOutputWriter | asyncio.StreamWriter | TransformedStreamWriter,
    line: bytes,
) -> bool:
    if isinstance(writer, TransformedStreamWriter):
        line = writer.transform(line)
        writer = writer.wrapped

    # StreamWriters like a subprocess's stdin need special consideration
    if isinstance(writer, asyncio.StreamWriter):
        try:
            writer.write(line)
            await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            await writer.wait_closed()
            return False
    else:
        writer.writeline(line.decode(errors="replace"))

    return True


async def capture_subprocess_output(
    reader: asyncio.StreamReader | None,
    *line_writers: (
        SubprocessOutputWriter | asyncio.StreamWriter | TransformedStreamWriter
    ),
) -> None:
    """Capture in real time the output stream of a subprocess that is run async.

    The stream has been set to asyncio.subprocess.PIPE and is provided using
    reader to this function.

    As new lines are captured for reader, they are written to output_stream.
    This async function should be run with await asyncio.wait() while waiting
    for the subprocess to end.

    Args:
        reader: `asyncio.StreamReader` object that is the output stream of the
            subprocess.
        line_writers: A `StreamWriter`, or an object with a `writeline` method.
    """
    while reader and not reader.at_eof():
        line = await reader.readline()
        if not line:
            continue

        for writer in line_writers:
            if not await _write_line_writer(writer, line):
                # If the destination stream is closed, we can stop capturing output.
                return
