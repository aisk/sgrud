"""The Tasks tab: the asyncio tasks as a tree of who awaits whom, and the stack of one."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual.widgets import Tree
from textual.widgets.tree import TreeNode

from ...models import Snapshot, Task
from ..widgets import StackPanel
from .common import View

if TYPE_CHECKING:
    from ..base import InspectorApp


def _ancestors(node: TreeNode) -> list[TreeNode]:
    out = []
    parent = node.parent
    while parent is not None:
        out.append(parent)
        parent = parent.parent
    return out


class TasksView(View):
    """``#tasks-tree`` and ``#task-stack``."""

    def __init__(self, app: InspectorApp) -> None:
        super().__init__(app)
        #: The id of the task whose stack is shown, ``None`` before the first tasks.
        self.selected: int | None = None
        self._last: Task | None = None
        #: Ids of the tasks the user collapsed in the tree.
        self.collapsed: set[int] = set()

    def reset(self) -> None:
        """Forget the selection and the tree of the target shown."""
        self.selected = None
        self._last = None
        self.collapsed.clear()
        self.app.query_one("#task-stack", StackPanel).show("", ())
        tree = self.app.query_one("#tasks-tree", Tree)
        tree.clear()
        tree.cursor_line = -1

    def update(self, snap: Snapshot) -> None:
        tree = self.app.query_one("#tasks-tree", Tree)
        children = snap.task_children()
        tree.root.label = f"asyncio ({len(snap.tasks)} tasks)"
        if "tasks" not in snap.errors:
            # A failed read is no reason to forget what the user collapsed.
            self.collapsed &= {t.id for t in snap.tasks}
        cursor_line = tree.cursor_line
        in_view = tree.scroll_y <= cursor_line < tree.scroll_y + max(tree.size.height, 1)
        tree.clear()
        # The first node of every task, in display order: a task awaited by
        # several others appears under each of them.
        nodes: dict[int, TreeNode] = {}

        def add(parent: TreeNode, task: Task, seen: frozenset[int]) -> None:
            label = Text.assemble(
                (task.name, "bold"),
                f"  {task.frames[0].funcname if task.frames else '?'}",
                (f"  tid {task.thread_id}", "dim"),
            )
            kids = children.get(task.id, [])
            node = parent.add(
                label,
                data=task.id,
                expand=task.id not in self.collapsed,
                allow_expand=bool(kids),
            )
            nodes.setdefault(task.id, node)
            if task.id in seen:
                node.add_leaf("(cycle)")
                return
            for k in kids:
                add(node, k, seen | {task.id})

        for root in children.get(None, []):
            add(tree.root, root, frozenset())
        tree.root.expand()
        if cursor_line >= 0:
            target = nodes.get(self.selected) if self.selected is not None else None
            # Under a collapsed parent the task has no line: use the parent.
            while target is not None and not all(
                n.is_expanded for n in _ancestors(target) if n is not tree.root
            ):
                target = target.parent
            tree.get_node_at_line(0)  # lays the lines out, so node.line is valid
            if target is not None and target.line >= 0:
                tree.cursor_line = target.line
                if in_view:
                    tree.scroll_to_node(target, animate=False)
            else:
                tree.cursor_line = min(cursor_line, tree.last_line)
        if self.selected is None and snap.tasks:
            roots = children.get(None, [])
            self.selected = (roots[0] if roots else snap.tasks[0]).id
        self.show(snap.task(self.selected) if self.selected else None)

    def show(self, task: Task | None) -> None:
        """Show the stack of ``task``, or the last one seen when it is gone."""
        panel = self.app.query_one("#task-stack", StackPanel)
        if task is not None:
            self._last = task
            panel.show(f"{task.name} (0x{task.id:x})", task.frames)
            return
        last = self._last
        if last is None:
            panel.show("select a task", ())
        else:
            reason = "process exited" if self.app.exited else "task finished"
            panel.show(
                f"{last.name} (0x{last.id:x})  ({reason}, last seen stack)", last.frames, stale=True
            )

    def highlighted(self, node: TreeNode) -> None:
        """The cursor moved to ``node``."""
        if isinstance(node.data, int) and self.app.snapshot is not None:
            self.selected = node.data
            self.show(self.app.snapshot.task(self.selected))

    def collapse(self, node: TreeNode) -> None:
        """The user collapsed ``node``."""
        if isinstance(node.data, int):
            self.collapsed.add(node.data)

    def expand(self, node: TreeNode) -> None:
        """The user expanded ``node``."""
        if isinstance(node.data, int):
            self.collapsed.discard(node.data)
