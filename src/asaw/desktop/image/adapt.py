"""The three changes made to NOCA's controllers, both for programs made with GTK 4 (GNOME's Settings, Files, Text Editor):

  place  asked where something is on the screen they answer 0,0, but they do say where it is in their own window. That answer is taken
         then; the caller adds the window's place (asaw/desktop/control.py)
  name   an entry of a menu has no name and points to the label that holds its words. Without them nobody could tell "Move to Trash"
         from "Copy", so they are read from there
  ready  such an entry says that it is "sensitive" and leaves out "enabled", which means the same for them; NOCA would not press it

The build stops when the lines are not the ones this was written for."""
import pathlib
import sys

root = pathlib.Path(sys.argv[1]) / "computer_controller"

SEMANTIC = root / "platforms/linux/semantic.py"
CHANGES = [(SEMANTIC, '''            lambda: component.get_extents(self._atspi.CoordType.SCREEN),
        )
''', '''        if getattr(extents, "x", None) == 0 and getattr(extents, "y", None) == 0:
            inside = self._call(
                "get_extents",
                deadline_ns,
                lambda: component.get_extents(self._atspi.CoordType.WINDOW),
            )
            if getattr(inside, "width", 0) > 0:
                extents = inside
'''), (SEMANTIC, '''        value = self._call("get_name", deadline_ns, element.get_name)
''', '''        if not value:
            def words() -> str:
                try:
                    for relation in element.get_relation_set() or ():
                        if relation.get_relation_type() != self._atspi.RelationType.LABELLED_BY:
                            continue
                        for index in range(min(relation.get_n_targets(), 4)):
                            label = relation.get_target(index)
                            held = label.get_name() or (self._atspi.Text.get_text(label.get_text_iface(), 0, 200) if label.get_text_iface() else "")
                            if held:
                                return str(held)
                except Exception:  # a label that is gone names nothing
                    pass
                return ""
            value = self._call("get_name", deadline_ns, words)
''')]

for path, old, more in CHANGES:
    text = path.read_text()
    if text.count(old) != 1:
        sys.exit("NOCA's %s is not the version these changes were written for" % path.name)
    text = text.replace(old, old + more)
    compile(text, str(path), "exec")
    path.write_text(text)

path = root / "core/semantic.py"
text, old = path.read_text(), 'enabled="enabled" in node.states,'
if text.count(old) != 1:
    sys.exit("NOCA's %s is not the version these changes were written for" % path.name)
path.write_text(text.replace(old, 'enabled="enabled" in node.states or "sensitive" in node.states,'))
