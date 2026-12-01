"""Tema visual de la app."""
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication


def aplicar_tema(app: QApplication) -> None:
    """Tema oscuro Fusion de la app (también lo usa tools/capturar_pantallas.py)."""
    app.setApplicationName("KingStar Discover")
    app.setStyle("Fusion")

    # Dark palette for Fusion
    from PyQt6.QtGui import QPalette, QColor

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#181825"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#e0e4f0"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#1e1e2e"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#232336"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#e0e4f0"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#363650"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#e0e4f0"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#7aa2f7"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#1a1b26"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#232336"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#e0e4f0"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#6b6e8a"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#565876"))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#565876"))
    app.setPalette(palette)

    font = QFont("Segoe UI", 10)
    app.setFont(font)
