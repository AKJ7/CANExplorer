import QtQuick 2.15
import CanExplorer 1.0

// Arc gauge of a value between a minimum and a maximum (a pinned dashboard tile).
Canvas {
    id: root
    property real value: 0
    property real minimum: 0
    property real maximum: 100
    property string text: ""
    property string unit: ""
    property color color: Theme.accent

    onValueChanged: requestPaint()
    onMinimumChanged: requestPaint()
    onMaximumChanged: requestPaint()
    onColorChanged: requestPaint()
    onWidthChanged: requestPaint()
    onHeightChanged: requestPaint()

    onPaint: {
        const ctx = getContext("2d")
        ctx.reset()
        const radius = Math.max(4, Math.min(width / 2, height * 0.75) - 8)
        const cx = width / 2, cy = height * 0.78
        const start = Math.PI * 0.85, end = Math.PI * 2.15
        const span = maximum - minimum || 1
        const fraction = Math.max(0, Math.min(1, (value - minimum) / span))
        ctx.lineWidth = 10
        ctx.lineCap = "round"
        ctx.strokeStyle = Theme.alpha(Theme.border, 0.6)
        ctx.beginPath(); ctx.arc(cx, cy, radius, start, end); ctx.stroke()
        ctx.strokeStyle = color
        ctx.beginPath(); ctx.arc(cx, cy, radius, start, start + (end - start) * fraction); ctx.stroke()
        ctx.fillStyle = Theme.text
        ctx.font = "bold 18px sans-serif"
        ctx.textAlign = "center"
        ctx.textBaseline = "middle"
        ctx.fillText(text, cx, cy - radius * 0.25)
        ctx.font = "11px sans-serif"
        ctx.fillStyle = Theme.muted
        ctx.fillText(unit, cx, cy + 4)
        ctx.textAlign = "left"
        ctx.fillText(Number(minimum).toPrecision(4).replace(/\.?0+$/, ""), cx - radius, cy + 16)
        ctx.textAlign = "right"
        ctx.fillText(Number(maximum).toPrecision(4).replace(/\.?0+$/, ""), cx + radius, cy + 16)
    }
}
