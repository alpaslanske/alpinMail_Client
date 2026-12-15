DARK_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #0f172a;
    color: #f1f5f9;
}
QScrollArea {
    border: none;
    background-color: #0f172a;
}
QWidget#sidebarContainer {
    background-color: #1e293b;
    border-right: 1px solid #334155;
}
QLabel#brandLabel {
    color: #f8fafc;
    font-weight: bold;
    font-size: 15px;
    letter-spacing: 0.4px;
    padding-bottom: 6px;
    background: transparent;
}
QListWidget#navRail {
    background-color: #1e293b;
    color: #f8fafc;
    border: none;
    font-size: 14px;
}
QListWidget#navRail::item {
    padding: 16px 12px;
}
QListWidget#navRail::item:selected {
    background-color: #2563eb;
    color: #ffffff;
    font-weight: bold;
}
QListWidget#navRail::item:hover:!selected {
    background-color: #334155;
}
QPushButton#themeToggleBtn {
    background-color: #334155;
    color: #f8fafc;
    border: 1px solid #475569;
    border-radius: 6px;
    padding: 8px 10px;
    margin: 8px 10px 12px 10px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#themeToggleBtn:hover {
    background-color: #475569;
}
QLabel#activeFolderBanner {
    background-color: #0f172a;
    color: #38bdf8;
    font-weight: bold;
    font-size: 13px;
    padding: 6px 10px;
    border: 1px solid #334155;
    border-radius: 4px;
}
QLabel#folderSectionHeader {
    color: #94a3b8;
    font-weight: bold;
    font-size: 11px;
    letter-spacing: 0.8px;
    padding: 4px 6px 2px 6px;
    background: transparent;
}
QFrame#folderSectionDivider {
    background-color: #334155;
    max-height: 1px;
    min-height: 1px;
    margin: 4px 2px;
}
QWidget#mailHeaderBox {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 6px;
}
QWidget#remoteImgBanner {
    background-color: #334155;
    border-radius: 4px;
    padding: 2px;
}
QLabel#remoteImgLabel {
    color: #fde68a;
    background: transparent;
}
QWidget#pgpImportBanner {
    background-color: #1e3a8a;
    border-radius: 4px;
    padding: 2px;
}
QLabel#attachedPgpLabel {
    color: #dbeafe;
    background: transparent;
}
QGroupBox {
    border: 1px solid #334155;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 10px;
    font-weight: bold;
    color: #cbd5e1;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
}
QLineEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QListWidget, QTreeWidget, QTableWidget {
    background-color: #1e293b;
    color: #f1f5f9;
    border: 1px solid #334155;
    border-radius: 4px;
    padding: 4px;
}
QComboBox QAbstractItemView {
    background-color: #1e293b;
    color: #f1f5f9;
    selection-background-color: #2563eb;
    selection-color: #ffffff;
}
QTableWidget {
    alternate-background-color: #263142;
    gridline-color: #334155;
}
QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
QTreeWidget::item {
    padding: 5px 4px;
    border-radius: 4px;
}
QTreeWidget::item:hover:!selected {
    background-color: #334155;
}
QHeaderView::section {
    background-color: #0f172a;
    color: #cbd5e1;
    border: 1px solid #334155;
    padding: 5px;
    font-weight: bold;
}
QPushButton {
    background-color: #334155;
    color: #f8fafc;
    border: 1px solid #475569;
    border-radius: 4px;
    padding: 5px 10px;
}
QPushButton:hover {
    background-color: #475569;
}
QPushButton:disabled {
    background-color: #1e293b;
    color: #64748b;
}
QCheckBox {
    color: #e2e8f0;
}
QMenu {
    background-color: #1e293b;
    color: #f1f5f9;
    border: 1px solid #475569;
}
QMenu::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
"""

LIGHT_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #f1f5f9;
    color: #0f172a;
}
QScrollArea {
    border: none;
    background-color: #f1f5f9;
}
QWidget#sidebarContainer {
    background-color: #e2e8f0;
    border-right: 1px solid #cbd5e1;
}
QLabel#brandLabel {
    color: #0f172a;
    font-weight: bold;
    font-size: 15px;
    letter-spacing: 0.4px;
    padding-bottom: 6px;
    background: transparent;
}
QListWidget#navRail {
    background-color: #e2e8f0;
    color: #1e293b;
    border: none;
    font-size: 14px;
}
QListWidget#navRail::item {
    padding: 16px 12px;
}
QListWidget#navRail::item:selected {
    background-color: #2563eb;
    color: #ffffff;
    font-weight: bold;
}
QListWidget#navRail::item:hover:!selected {
    background-color: #cbd5e1;
}
QPushButton#themeToggleBtn {
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    padding: 8px 10px;
    margin: 8px 10px 12px 10px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#themeToggleBtn:hover {
    background-color: #e2e8f0;
}
QLabel#activeFolderBanner {
    background-color: #ffffff;
    color: #0369a1;
    font-weight: bold;
    font-size: 13px;
    padding: 6px 10px;
    border: 1px solid #cbd5e1;
    border-radius: 4px;
}
QLabel#folderSectionHeader {
    color: #475569;
    font-weight: bold;
    font-size: 11px;
    letter-spacing: 0.8px;
    padding: 4px 6px 2px 6px;
    background: transparent;
}
QFrame#folderSectionDivider {
    background-color: #cbd5e1;
    max-height: 1px;
    min-height: 1px;
    margin: 4px 2px;
}
QWidget#mailHeaderBox {
    background-color: #ffffff;
    border: 1px solid #cbd5e1;
    border-radius: 6px;
}
QWidget#remoteImgBanner {
    background-color: #fef3c7;
    border: 1px solid #f59e0b;
    border-radius: 4px;
    padding: 2px;
}
QLabel#remoteImgLabel {
    color: #92400e;
    background: transparent;
}
QWidget#pgpImportBanner {
    background-color: #dbeafe;
    border: 1px solid #3b82f6;
    border-radius: 4px;
    padding: 2px;
}
QLabel#attachedPgpLabel {
    color: #1e40af;
    background: transparent;
}
QGroupBox {
    border: 1px solid #cbd5e1;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 10px;
    font-weight: bold;
    color: #334155;
    background-color: #f8fafc;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
}
QLineEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QListWidget, QTreeWidget, QTableWidget {
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
    border-radius: 4px;
    padding: 4px;
}
QComboBox QAbstractItemView {
    background-color: #ffffff;
    color: #0f172a;
    selection-background-color: #2563eb;
    selection-color: #ffffff;
}
QTableWidget {
    alternate-background-color: #f8fafc;
    gridline-color: #e2e8f0;
}
QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
QTreeWidget::item {
    padding: 5px 4px;
    border-radius: 4px;
}
QTreeWidget::item:hover:!selected {
    background-color: #e2e8f0;
}
QHeaderView::section {
    background-color: #e2e8f0;
    color: #1e293b;
    border: 1px solid #cbd5e1;
    padding: 5px;
    font-weight: bold;
}
QPushButton {
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
    border-radius: 4px;
    padding: 5px 10px;
}
QPushButton:hover {
    background-color: #e2e8f0;
}
QPushButton:disabled {
    background-color: #f1f5f9;
    color: #94a3b8;
}
QCheckBox {
    color: #0f172a;
}
QMenu {
    background-color: #ffffff;
    color: #0f172a;
    border: 1px solid #cbd5e1;
}
QMenu::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
"""


GRAY_QSS = """
QMainWindow, QDialog, QWidget {
    background-color: #d7dde6;
    color: #0f172a;
}
QScrollArea {
    border: none;
    background-color: #cfd6e0;
}
QWidget#sidebarContainer {
    background-color: #c1cad6;
    border-right: 1px solid #9aa5b4;
}
QLabel#brandLabel {
    color: #0f172a;
    font-weight: bold;
    font-size: 15px;
    letter-spacing: 0.4px;
    padding-bottom: 6px;
    background: transparent;
}
QListWidget#navRail {
    background-color: #c1cad6;
    color: #1e293b;
    border: none;
    font-size: 14px;
}
QListWidget#navRail::item {
    padding: 16px 12px;
}
QListWidget#navRail::item:selected {
    background-color: #2563eb;
    color: #ffffff;
    font-weight: bold;
}
QListWidget#navRail::item:hover:!selected {
    background-color: #b1bccb;
}
QPushButton#themeToggleBtn {
    background-color: #dde2ea;
    color: #0f172a;
    border: 1px solid #9aa5b4;
    border-radius: 6px;
    padding: 8px 10px;
    margin: 8px 10px 12px 10px;
    font-size: 12px;
    font-weight: bold;
}
QPushButton#themeToggleBtn:hover {
    background-color: #c6cfdb;
}
QLabel#activeFolderBanner {
    background-color: #dde2ea;
    color: #0369a1;
    font-weight: bold;
    font-size: 13px;
    padding: 6px 10px;
    border: 1px solid #9aa5b4;
    border-radius: 4px;
}
QLabel#folderSectionHeader {
    color: #334155;
    font-weight: bold;
    font-size: 11px;
    letter-spacing: 0.8px;
    padding: 4px 6px 2px 6px;
    background: transparent;
}
QFrame#folderSectionDivider {
    background-color: #9aa5b4;
    max-height: 1px;
    min-height: 1px;
    margin: 4px 2px;
}
QWidget#mailHeaderBox {
    background-color: #dde2ea;
    border: 1px solid #9aa5b4;
    border-radius: 6px;
}
QWidget#remoteImgBanner {
    background-color: #ebdcb9;
    border: 1px solid #d97706;
    border-radius: 4px;
    padding: 2px;
}
QLabel#remoteImgLabel {
    color: #78350f;
    background: transparent;
}
QWidget#pgpImportBanner {
    background-color: #c7d9f2;
    border: 1px solid #2563eb;
    border-radius: 4px;
    padding: 2px;
}
QLabel#attachedPgpLabel {
    color: #1e3a8a;
    background: transparent;
}
QGroupBox {
    border: 1px solid #9aa5b4;
    border-radius: 6px;
    margin-top: 10px;
    padding-top: 10px;
    font-weight: bold;
    color: #1e293b;
    background-color: #d7dde6;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
}
QLineEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QListWidget, QTreeWidget, QTableWidget {
    background-color: #e2e7ee;
    color: #0f172a;
    border: 1px solid #9aa5b4;
    border-radius: 4px;
    padding: 4px;
}
QComboBox QAbstractItemView {
    background-color: #e2e7ee;
    color: #0f172a;
    selection-background-color: #2563eb;
    selection-color: #ffffff;
}
QTableWidget {
    alternate-background-color: #d7dde6;
    gridline-color: #b4becb;
}
QTableWidget::item:selected, QTreeWidget::item:selected, QListWidget::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
QTreeWidget::item {
    padding: 5px 4px;
    border-radius: 4px;
}
QTreeWidget::item:hover:!selected {
    background-color: #cbd3df;
}
QHeaderView::section {
    background-color: #c6cfdb;
    color: #1e293b;
    border: 1px solid #9aa5b4;
    padding: 5px;
    font-weight: bold;
}
QPushButton {
    background-color: #dde2ea;
    color: #0f172a;
    border: 1px solid #9aa5b4;
    border-radius: 4px;
    padding: 5px 10px;
}
QPushButton:hover {
    background-color: #c6cfdb;
}
QPushButton:disabled {
    background-color: #d5dce6;
    color: #64748b;
}
QCheckBox {
    color: #0f172a;
}
QMenu {
    background-color: #e2e7ee;
    color: #0f172a;
    border: 1px solid #9aa5b4;
}
QMenu::item:selected {
    background-color: #2563eb;
    color: #ffffff;
}
"""


def is_light_surface(theme_name: str) -> bool:
    return (theme_name or "dark").lower() in ("light", "gray")


def get_theme_qss(theme_name: str) -> str:
    t = (theme_name or "dark").lower()
    if t == "light":
        return LIGHT_QSS
    if t == "gray":
        return GRAY_QSS
    return DARK_QSS
