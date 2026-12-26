"""Live-append tailer for streaming CLI agent outputs."""

from __future__ import annotations

from dataclasses import dataclass

from term_reader.text.block_detector import GridLine, is_rule_line, strip_bottom_chrome_index
from term_reader.uia.terminal_bridge import TerminalSnapshot


@dataclass
class LiveTailState:
    """Tracks committed buffer rows and detects newly stabilized streaming lines."""

    committed_end_row: int
    last_pending_signature: str = ""
    pending_stable_polls: int = 0
    in_open_fence: bool = False
    sealed: bool = False

    def poll_delta(self, snapshot: TerminalSnapshot) -> list[GridLine]:
        """Inspect a fresh terminal snapshot and return newly stabilized GridLines to append.

        Strategy:
          - Strip bottom TUI chrome (spinners, dividers, status footer, user input box).
          - HARD STOP (seal) if a new user prompt or input box divider (`────` + `>` / `❯` / `›`)
            appears below `committed_end_row` so TermReader NEVER reads text the user is typing
            in the chat input box while listening!
          - Any lines below `committed_end_row` except the very last line are already finalized
            by a newline (unless we are inside an unclosed ``` code fence).
          - The final line is committed once it stays unchanged for 2 consecutive polls (~1.2s)
            or ends with sentence-ending punctuation.
        """
        if self.sealed or not snapshot.lines:
            return []

        live_end = strip_bottom_chrome_index(snapshot.lines)
        if live_end <= self.committed_end_row:
            return []

        # Stop immediately before any new user prompt or input box (`────` followed by `>`/`❯`/`›`)
        capped_end = live_end
        for r in range(self.committed_end_row + 1, live_end + 1):
            raw = snapshot.lines[r].rstrip()
            stripped = raw.strip()
            if is_rule_line(stripped):
                # Look ahead 1-2 lines for a user input prompt glyph (`>` / `❯` / `›`)
                for nxt_r in range(r + 1, min(len(snapshot.lines), r + 3)):
                    ns = snapshot.lines[nxt_r].strip()
                    if ns.startswith((">", "❯", "›")):
                        capped_end = r - 1
                        self.sealed = True
                        break
                if self.sealed:
                    break
            elif raw.startswith(("> ", "❯ ", "› ")) and not raw.startswith("> [!"):
                # A new user turn started below the agent's reply — seal tailing!
                capped_end = r - 1
                self.sealed = True
                break

        if capped_end <= self.committed_end_row:
            return []

        new_rows = [
            GridLine(row=r, text=snapshot.lines[r].rstrip())
            for r in range(self.committed_end_row + 1, capped_end + 1)
        ]
        if not new_rows:
            return []

        # Avoid emitting half-written fenced code blocks until the closing ``` arrives
        fence_parity = self.in_open_fence
        for gl in new_rows:
            if gl.text.strip().startswith("```"):
                fence_parity = not fence_parity

        tail_sig = f"{live_end}:{new_rows[-1].text}"
        if tail_sig == self.last_pending_signature:
            self.pending_stable_polls += 1
        else:
            self.last_pending_signature = tail_sig
            self.pending_stable_polls = 0

        if fence_parity:
            # Wait until closing fence appears (or stream stays quiet for 4 polls)
            if self.pending_stable_polls < 4:
                return []

        # Commit all lines except possibly the last still-growing line
        last_text = new_rows[-1].text.strip()
        tail_complete = (
            self.pending_stable_polls >= 2
            or not last_text
            or last_text.endswith((".", "!", "?", ":", "```"))
        )

        if tail_complete:
            commit = new_rows
        elif len(new_rows) >= 2:
            commit = new_rows[:-1]
        else:
            return []

        for gl in commit:
            if gl.text.strip().startswith("```"):
                self.in_open_fence = not self.in_open_fence

        self.committed_end_row = commit[-1].row
        if tail_complete:
            self.last_pending_signature = ""
            self.pending_stable_polls = 0
        return commit
