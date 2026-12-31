"""The Advanced Import window itself (needs PySide6; opened through ui.open_advanced)."""
import os

from PySide6 import QtCore, QtGui, QtWidgets

from . import plan as P

Qt = QtCore.Qt
COLORS = {P.NEW: "#5cb85c", P.SAME: "#8a8a8a", P.BLENDER: "#4a90e2", P.UNREAL: "#e0a030",
          P.BOTH: "#e05555", P.NO_RECORD: "#d4a020", P.GONE: "#b07cd8", P.PRESENT: "#9a9a9a"}
HELP = {
    P.NEW: "Not in Unreal yet",
    P.SAME: "Same in Blender and Unreal",
    P.BLENDER: "Blender has a newer version",
    P.UNREAL: "You edited it in Unreal; Blender did not change it",
    P.BOTH: "You edited it in Unreal and Blender changed it too",
    P.NO_RECORD: "Differs from Blender; it was imported before edits were tracked, so the plugin "
                 "can't tell which side changed",
    P.GONE: "In Unreal from an earlier import, but no longer in this export",
    P.PRESENT: "Already in the map; ticked = replaced from Blender, unticked = left as it is",
}
ROLE = Qt.UserRole + 1


class AdvancedImportWindow(QtWidgets.QWidget):
    def __init__(self, manifest_path, on_import, build=P.build_plan, save=P.save_choices,
                 to_options=P.options_from_plan):
        super().__init__(None, Qt.Window)
        self.setWindowTitle("Blender Bridge - Advanced Import")
        self.resize(980, 680)
        self._build, self._save, self._to_options, self._on_import = build, save, to_options, on_import
        self.plan = None
        self._updating = False

        lay = QtWidgets.QVBoxLayout(self)
        row = QtWidgets.QHBoxLayout()
        self.path = QtWidgets.QLineEdit(manifest_path or "")
        self.path.setReadOnly(True)
        browse = QtWidgets.QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        reload_ = QtWidgets.QPushButton("Reload")
        reload_.clicked.connect(lambda: self.load(self.path.text()))
        row.addWidget(QtWidgets.QLabel("Export:"))
        row.addWidget(self.path, 1)
        row.addWidget(browse)
        row.addWidget(reload_)
        lay.addLayout(row)

        self.header = QtWidgets.QLabel()
        self.header.setWordWrap(True)
        f = self.header.font()
        f.setPointSize(f.pointSize() + 2)
        f.setBold(True)
        self.header.setFont(f)
        lay.addWidget(self.header)
        self.subheader = QtWidgets.QLabel()
        self.subheader.setWordWrap(True)
        lay.addWidget(self.subheader)

        frow = QtWidgets.QHBoxLayout()
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Filter by name...")
        self.search.textChanged.connect(self._filter)
        self.show_same = QtWidgets.QCheckBox("Show unchanged")
        self.show_same.toggled.connect(self._filter)
        frow.addWidget(self.search, 1)
        frow.addWidget(self.show_same)
        lay.addLayout(frow)

        self.tree = QtWidgets.QTreeWidget()
        self.tree.setColumnCount(4)
        self.tree.setHeaderLabels(["Item", "Status", "Use", "Details"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setUniformRowHeights(True)
        h = self.tree.header()
        h.setSectionResizeMode(0, QtWidgets.QHeaderView.Interactive)
        h.resizeSection(0, 330)
        h.resizeSection(1, 190)
        h.resizeSection(2, 190)
        h.setStretchLastSection(True)
        self.tree.itemChanged.connect(self._changed)
        lay.addWidget(self.tree, 1)

        self.summary = QtWidgets.QLabel()
        lay.addWidget(self.summary)
        brow = QtWidgets.QHBoxLayout()
        for text, state in (("Tick all", True), ("Untick all", False)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, s=state: self._tick_all(s))
            brow.addWidget(b)
        brow.addStretch(1)
        cancel = QtWidgets.QPushButton("Cancel")
        cancel.clicked.connect(self.close)
        self.go = QtWidgets.QPushButton("Import")
        self.go.setDefault(True)
        self.go.clicked.connect(self._import)
        brow.addWidget(cancel)
        brow.addWidget(self.go)
        lay.addLayout(brow)

        self.load(manifest_path)

    # ----------------------------------------------------------------- loading
    def _browse(self):
        start = os.path.dirname(self.path.text()) if self.path.text() else os.path.expanduser("~")
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Pick a Blender Bridge export", start,
                                                        "manifest.json (manifest.json);;JSON (*.json)")
        if path:
            self.load(path)

    def load(self, path):
        self.path.setText(path or "")
        self.tree.clear()
        self.plan = None
        if not path or not os.path.isfile(path):
            self.header.setText("No export found")
            self.subheader.setText("Export from Blender first, or pick a manifest.json with Browse.")
            self.go.setEnabled(False)
            return
        try:
            self.plan = self._build(path)
        except Exception as exc:
            self.header.setText("Could not read this export")
            self.subheader.setText(str(exc))
            self.go.setEnabled(False)
            return
        p = self.plan
        if p["first_import"]:
            self.header.setText(f"First import of '{p['name']}'")
            self.subheader.setText(f"Into {p['root']}. Untick anything you don't want in Unreal.")
            self.show_same.setChecked(True)
        else:
            self.header.setText(f"Re-import of '{p['name']}'")
            extra = ""
            if p.get("map_exists") and not p.get("map_open"):
                extra = " Open the export's map first to see which lights and cameras are already in it."
            self.subheader.setText(
                f"Into {p['root']}. Pick what wins where Blender and Unreal differ. Unticked items are "
                f"left exactly as they are in Unreal. Map actors and Blueprints are rebuilt from Blender." + extra)
            self.show_same.setChecked(False)
        self.tree.setColumnHidden(2, bool(p["first_import"]))     # nothing to choose on a first import
        self._populate()
        self.go.setEnabled(True)

    def _populate(self):
        self._updating = True
        self.tree.clear()
        bold = QtGui.QFont()
        bold.setBold(True)
        for g in self.plan["groups"]:
            top = QtWidgets.QTreeWidgetItem([g["title"]])
            top.setFont(0, bold)
            top.setFlags(top.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
            self.tree.addTopLevelItem(top)
            interesting = False
            for it in g["items"]:
                row = QtWidgets.QTreeWidgetItem([it["name"], it["status"], "", it.get("note", "")])
                row.setFlags(row.flags() | Qt.ItemIsUserCheckable)
                row.setCheckState(0, Qt.Checked if it["tick"] else Qt.Unchecked)
                row.setData(0, ROLE, it)
                row.setForeground(1, QtGui.QBrush(QtGui.QColor(COLORS.get(it["status"], "#888"))))
                row.setToolTip(1, HELP.get(it["status"], ""))
                row.setToolTip(3, it.get("note", ""))
                top.addChild(row)
                if it["status"] == P.GONE:
                    row.setText(2, "Delete when ticked")
                elif len(it["choices"]) > 1 and it["status"] not in (P.NEW, P.SAME):
                    box = QtWidgets.QComboBox()
                    for c in it["choices"]:
                        box.addItem(P.CHOICES[c], c)
                    box.setCurrentIndex(max(0, it["choices"].index(it["choice"]) if it["choice"] in it["choices"] else 0))
                    box.currentIndexChanged.connect(lambda _i, b=box, item=it: self._choose(item, b))
                    self.tree.setItemWidget(row, 2, box)
                elif it["status"] in (P.NEW, P.BLENDER, P.SAME, P.PRESENT):
                    row.setText(2, "Blender")
                if it["status"] not in (P.SAME, P.PRESENT):
                    interesting = True
            top.setText(1, f"{len(g['items'])} item(s)")
            top.setExpanded(interesting or self.plan["first_import"])
        self._updating = False
        self._filter()
        self._summarize()

    # ----------------------------------------------------------------- interaction
    def _rows(self):
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            for j in range(top.childCount()):
                yield top, top.child(j)

    def _changed(self, row, column):
        if self._updating or column != 0:
            return
        it = row.data(0, ROLE)
        if it is not None:
            it["tick"] = row.checkState(0) == Qt.Checked
        self._summarize()

    def _choose(self, item, box):
        item["choice"] = box.currentData()
        self._summarize()

    def _tick_all(self, state):
        self._updating = True
        for top, row in self._rows():
            it = row.data(0, ROLE)
            if it["status"] == P.GONE or row.isHidden():
                continue
            row.setCheckState(0, Qt.Checked if state else Qt.Unchecked)
            it["tick"] = state
        self._updating = False
        self._summarize()

    def _filter(self):
        text = self.search.text().strip().lower()
        show_same = self.show_same.isChecked()
        for i in range(self.tree.topLevelItemCount()):
            top = self.tree.topLevelItem(i)
            visible = 0
            for j in range(top.childCount()):
                row = top.child(j)
                it = row.data(0, ROLE)
                hide = (not show_same and it["status"] == P.SAME) or (text and text not in it["name"].lower())
                row.setHidden(bool(hide))
                visible += 0 if hide else 1
            top.setHidden(visible == 0)

    def _summarize(self):
        if not self.plan:
            self.summary.setText("")
            return
        items = [it for g in self.plan["groups"] for it in g["items"]]
        take = sum(1 for it in items if it["tick"] and it["status"] != P.GONE)
        left = sum(1 for it in items if not it["tick"] and it["status"] != P.GONE)
        conflicts = sum(1 for it in items if it["status"] in (P.UNREAL, P.BOTH, P.NO_RECORD))
        keep = sum(1 for it in items if it["tick"] and it["choice"] in ("unreal", "merge")
                   and it["status"] in (P.UNREAL, P.BOTH, P.NO_RECORD))
        delete = sum(1 for it in items if it["tick"] and it["status"] == P.GONE)
        parts = [f"{take} item(s) from Blender", f"{left} left out / left as they are"]
        if conflicts:
            parts.append(f"{conflicts} edited in Unreal ({keep} keeping your edits)")
        if delete:
            parts.append(f"{delete} to delete")
        self.summary.setText(" | ".join(parts))

    def _import(self):
        if not self.plan:
            return
        delete = [it for g in self.plan["groups"] for it in g["items"] if it["tick"] and it["status"] == P.GONE]
        if delete:
            names = "\n".join(it["name"] for it in delete[:20]) + ("\n..." if len(delete) > 20 else "")
            r = QtWidgets.QMessageBox.question(self, "Delete assets?",
                                               f"These {len(delete)} asset(s) will be deleted from Unreal:\n\n{names}")
            if r != QtWidgets.QMessageBox.Yes:
                return
        self._save(self.plan)
        options = self._to_options(self.plan)
        path = self.plan["manifest"]
        self.close()
        self._on_import(path, options)
