package com.aitherium.aither;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.RadialGradient;
import android.graphics.RectF;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.view.HapticFeedbackConstants;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewParent;

/**
 * Touch-first concentric Radial Quick Menu drawn purely with Android Canvas (zero embedded browser).
 *
 * Layout:
 * - Center Hub: 1-tap Voice ("TALK") luminous cyan orb.
 * - Inner Ring: 4 primary UprizeOS domains (Basics, Agents, Broker, ZeroAuthy).
 * - Outer Ring: 8 contextual quick-action wedges across all four domains.
 *
 * Calls {@code getParent().requestDisallowInterceptTouchEvent(true)} on {@code ACTION_DOWN} so
 * press-drag-release never suffers scroll-stealing or browser {@code pointercancel} drops.
 */
final class UprizeRadialView extends View {
    interface Listener {
        void onCenterVoiceTap();
        void onDomainSelected(int domainIndex);
        void onWedgeActivated(int wedgeIndex);
    }

    private final float density;
    private final Paint fillPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint strokePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint glowPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint textPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint subTextPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint dotPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final RectF arcRect = new RectF();

    private Listener listener;
    private UprizeLauncher.SkinPreset skin = UprizeLauncher.AITHEROS;
    private UprizeLauncher.WedgeSpec[] wedges = UprizeLauncher.outerWedges(UprizeLauncher.AITHEROS);
    private int selectedDomain = 0;
    private UprizeLauncher.Hit hover = new UprizeLauncher.Hit(UprizeLauncher.Ring.NONE, -1);
    private boolean pressed = false;
    private int activePointerId = MotionEvent.INVALID_POINTER_ID;
    private int openDecisionCount = 0;

    UprizeRadialView(Context context) {
        super(context);
        density = context.getResources().getDisplayMetrics().density;
        strokePaint.setStyle(Paint.Style.STROKE);
        textPaint.setTextAlign(Paint.Align.CENTER);
        textPaint.setTypeface(Typeface.create("sans-serif-medium", Typeface.BOLD));
        subTextPaint.setTextAlign(Paint.Align.CENTER);
        subTextPaint.setTypeface(Typeface.create("sans-serif", Typeface.NORMAL));
        setClickable(true);
        setContentDescription("UprizeOS concentric radial quick menu");
    }

    void setListener(Listener l) {
        this.listener = l;
    }

    void setSkin(UprizeLauncher.SkinPreset next) {
        UprizeLauncher.SkinPreset p = next == null ? UprizeLauncher.AITHEROS : next;
        skin = p;
        wedges = UprizeLauncher.outerWedges(p);
        setContentDescription(p.shortName + " concentric radial quick menu");
        invalidate();
    }

    void setSelectedDomain(int index) {
        int clamped = Math.max(0, Math.min(UprizeLauncher.DOMAINS.length - 1, index));
        if (clamped != selectedDomain) {
            selectedDomain = clamped;
            invalidate();
        }
    }

    void setOpenDecisionCount(int count) {
        int next = Math.max(0, count);
        if (next != openDecisionCount) {
            openDecisionCount = next;
            invalidate();
        }
    }

    @Override
    protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        int w = MeasureSpec.getSize(widthMeasureSpec);
        int preferred = Math.round(316 * density);
        int size = w > 0 ? Math.min(w, Math.round(360 * density)) : preferred;
        size = Math.max(Math.round(260 * density), size);
        setMeasuredDimension(w > 0 ? w : size, size);
    }

    private float outerRadius() {
        return Math.min(getWidth(), getHeight()) * 0.47f;
    }

    private float innerRadius(float outerR) {
        return outerR * 0.57f;
    }

    private float centerRadius(float outerR) {
        return outerR * 0.27f;
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        float w = getWidth();
        float h = getHeight();
        if (w <= 0 || h <= 0) return;

        float cx = w * 0.5f;
        float cy = h * 0.5f;
        float outerR = outerRadius();
        float innerR = innerRadius(outerR);
        float centerR = centerRadius(outerR);

        // Ambient void-cyan glow behind the concentric rings
        int domainAccent = UprizeLauncher.DOMAINS[selectedDomain].accentArgb;
        int glowCenter = (domainAccent & 0x00FFFFFF) | 0x26000000;
        glowPaint.setShader(new RadialGradient(
                cx, cy, Math.max(1f, outerR * 1.06f),
                new int[] {glowCenter, 0x1000E5FF, 0x00000000},
                new float[] {0.20f, 0.72f, 1.0f},
                Shader.TileMode.CLAMP));
        canvas.drawCircle(cx, cy, outerR * 1.04f, glowPaint);

        // ---- Outer ring: 8 quick-action wedges
        int outerN = wedges.length;
        float outerSweep = 360f / outerN;
        float outerMidR = (innerR + outerR) * 0.5f;
        arcRect.set(cx - outerR, cy - outerR, cx + outerR, cy + outerR);

        for (int i = 0; i < outerN; i++) {
            UprizeLauncher.WedgeSpec wedge = wedges[i];
            boolean isHover = pressed && hover.ring == UprizeLauncher.Ring.OUTER && hover.index == i;
            boolean inSelectedDomain = UprizeLauncher.DOMAINS[selectedDomain].id.equals(wedge.domain);
            float startAngle = -90f + (i * outerSweep) - (outerSweep * 0.5f);

            int fill = isHover ? 0xFF0A2A38 : (inSelectedDomain ? 0xFF061624 : Ui.CARD);
            fillPaint.setColor(fill);
            canvas.drawArc(arcRect, startAngle, outerSweep, true, fillPaint);

            strokePaint.setStrokeWidth((isHover ? 1.8f : 1.0f) * density);
            strokePaint.setColor(isHover ? skin.accentArgb : (inSelectedDomain ? ((skin.accentArgb & 0x00FFFFFF) | 0x88000000) : Ui.LINE));
            canvas.drawArc(arcRect, startAngle, outerSweep, true, strokePaint);
        }

        // Crisp outer rim
        strokePaint.setStrokeWidth(1.25f * density);
        strokePaint.setColor(Ui.LINE);
        canvas.drawCircle(cx, cy, outerR, strokePaint);

        // Outer wedge labels + domain dot
        textPaint.setTextSize(10.5f * density);
        Paint.FontMetrics ofm = textPaint.getFontMetrics();
        for (int i = 0; i < outerN; i++) {
            UprizeLauncher.WedgeSpec wedge = wedges[i];
            boolean isHover = pressed && hover.ring == UprizeLauncher.Ring.OUTER && hover.index == i;
            boolean inSelectedDomain = UprizeLauncher.DOMAINS[selectedDomain].id.equals(wedge.domain);
            double rad = Math.toRadians(-90.0 + i * outerSweep);
            float lx = cx + (float) Math.cos(rad) * outerMidR;
            float ly = cy + (float) Math.sin(rad) * outerMidR;

            int dotColor = UprizeLauncher.DOMAINS[UprizeLauncher.domainIndex(wedge.domain)].accentArgb;
            dotPaint.setColor(dotColor);
            canvas.drawCircle(lx, ly - 10.5f * density, 2.4f * density, dotPaint);

            textPaint.setColor(isHover ? skin.accentArgb : (inSelectedDomain ? Ui.INK : Ui.DIM));
            float ty = ly + 3.5f * density - (ofm.ascent + ofm.descent) * 0.5f;
            canvas.drawText(wedge.label, lx, ty, textPaint);

            if ("decisions".equals(wedge.id) && openDecisionCount > 0) {
                String badge = openDecisionCount > 9 ? "9+" : String.valueOf(openDecisionCount);
                dotPaint.setColor(0xFFF59E0B);
                canvas.drawCircle(lx + 24f * density, ly - 10f * density, 7.5f * density, dotPaint);
                subTextPaint.setColor(Ui.BG);
                subTextPaint.setTextSize(8.5f * density);
                Paint.FontMetrics bfm = subTextPaint.getFontMetrics();
                canvas.drawText(badge, lx + 24f * density,
                        ly - 10f * density - (bfm.ascent + bfm.descent) * 0.5f, subTextPaint);
            }
        }

        // ---- Inner ring: 4 primary domain arcs
        int innerN = UprizeLauncher.DOMAINS.length;
        float innerSweep = 360f / innerN;
        float innerMidR = (centerR + innerR) * 0.5f;
        arcRect.set(cx - innerR, cy - innerR, cx + innerR, cy + innerR);

        for (int i = 0; i < innerN; i++) {
            UprizeLauncher.DomainSpec dom = UprizeLauncher.DOMAINS[i];
            boolean isActive = (i == selectedDomain);
            boolean isHover = pressed && hover.ring == UprizeLauncher.Ring.INNER && hover.index == i;
            float startAngle = -90f + (i * innerSweep) - (innerSweep * 0.5f);

            int fill = isHover ? 0xFF0E3444 : (isActive ? 0xFF072030 : Ui.RAISED);
            fillPaint.setColor(fill);
            canvas.drawArc(arcRect, startAngle, innerSweep, true, fillPaint);

            strokePaint.setStrokeWidth((isActive || isHover ? 1.8f : 1.0f) * density);
            strokePaint.setColor(isActive || isHover ? dom.accentArgb : Ui.LINE);
            canvas.drawArc(arcRect, startAngle, innerSweep, true, strokePaint);
        }

        // Inner domain labels
        textPaint.setTextSize(11.0f * density);
        Paint.FontMetrics ifm = textPaint.getFontMetrics();
        for (int i = 0; i < innerN; i++) {
            UprizeLauncher.DomainSpec dom = UprizeLauncher.DOMAINS[i];
            boolean isActive = (i == selectedDomain);
            boolean isHover = pressed && hover.ring == UprizeLauncher.Ring.INNER && hover.index == i;
            double rad = Math.toRadians(-90.0 + i * innerSweep);
            float lx = cx + (float) Math.cos(rad) * innerMidR;
            float ly = cy + (float) Math.sin(rad) * innerMidR;
            textPaint.setColor(isActive || isHover ? dom.accentArgb : Ui.INK);
            float ty = ly - (ifm.ascent + ifm.descent) * 0.5f;
            canvas.drawText(dom.shortLabel, lx, ty, textPaint);
        }

        // ---- Center Hub: 1-tap Voice button
        boolean centerHover = pressed && hover.ring == UprizeLauncher.Ring.CENTER;
        fillPaint.setColor(Ui.BG);
        canvas.drawCircle(cx, cy, centerR + 2f * density, fillPaint);

        glowPaint.setShader(new RadialGradient(
                cx - centerR * 0.2f, cy - centerR * 0.25f, Math.max(1f, centerR * 1.35f),
                centerHover
                        ? new int[] {0xFFE0FCFF, 0xFF00E5FF, 0xFF0284C7}
                        : new int[] {0xFF0D3B4C, 0xFF041C2B, 0xFF020B14},
                new float[] {0f, 0.58f, 1f},
                Shader.TileMode.CLAMP));
        canvas.drawCircle(cx, cy, centerR, glowPaint);

        strokePaint.setStrokeWidth((centerHover ? 2.4f : 1.6f) * density);
        strokePaint.setColor(skin.accentArgb);
        canvas.drawCircle(cx, cy, centerR, strokePaint);

        // Minimalist voice waveform bars (pure Canvas, zero emoji)
        float barBaseY = cy - 7f * density;
        float[] heights = {5f, 11f, 15f, 11f, 5f};
        float spacing = 5.0f * density;
        strokePaint.setStrokeWidth(2.2f * density);
        strokePaint.setStrokeCap(Paint.Cap.ROUND);
        strokePaint.setColor(centerHover ? Ui.BG : skin.accentArgb);
        for (int i = 0; i < heights.length; i++) {
            float bx = cx + (i - 2) * spacing;
            float half = heights[i] * 0.5f * density;
            canvas.drawLine(bx, barBaseY - half, bx, barBaseY + half, strokePaint);
        }
        strokePaint.setStrokeCap(Paint.Cap.BUTT);

        textPaint.setTextSize(10.5f * density);
        textPaint.setColor(centerHover ? Ui.BG : Ui.INK);
        canvas.drawText("TALK", cx, cy + 16f * density, textPaint);
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        int action = event.getActionMasked();
        float cx = getWidth() * 0.5f;
        float cy = getHeight() * 0.5f;
        float outerR = outerRadius();
        float innerR = innerRadius(outerR);
        float centerR = centerRadius(outerR);

        switch (action) {
            case MotionEvent.ACTION_DOWN: {
                activePointerId = event.getPointerId(0);
                UprizeLauncher.Hit hit = UprizeLauncher.hitTest(
                        event.getX() - cx, event.getY() - cy, centerR, innerR, outerR,
                        UprizeLauncher.DOMAINS.length, UprizeLauncher.OUTER_WEDGES.length);
                if (hit.ring == UprizeLauncher.Ring.NONE) {
                    activePointerId = MotionEvent.INVALID_POINTER_ID;
                    return false;
                }
                ViewParent parent = getParent();
                if (parent != null) parent.requestDisallowInterceptTouchEvent(true);
                pressed = true;
                hover = hit;
                performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK);
                invalidate();
                return true;
            }
            case MotionEvent.ACTION_MOVE: {
                if (!pressed) return false;
                int ptr = event.findPointerIndex(activePointerId);
                if (ptr < 0) return true;
                UprizeLauncher.Hit next = UprizeLauncher.hitTest(
                        event.getX(ptr) - cx, event.getY(ptr) - cy, centerR, innerR, outerR,
                        UprizeLauncher.DOMAINS.length, UprizeLauncher.OUTER_WEDGES.length);
                if (next.ring != hover.ring || next.index != hover.index) {
                    hover = next;
                    if (next.ring != UprizeLauncher.Ring.NONE) {
                        performHapticFeedback(HapticFeedbackConstants.CLOCK_TICK);
                    }
                    invalidate();
                }
                return true;
            }
            case MotionEvent.ACTION_UP: {
                if (!pressed) return false;
                int ptr = event.findPointerIndex(activePointerId);
                UprizeLauncher.Hit finalHit = hover;
                if (ptr >= 0) {
                    finalHit = UprizeLauncher.hitTest(
                            event.getX(ptr) - cx, event.getY(ptr) - cy, centerR, innerR, outerR,
                            UprizeLauncher.DOMAINS.length, UprizeLauncher.OUTER_WEDGES.length);
                }
                resetTouch();
                dispatchHit(finalHit);
                return true;
            }
            case MotionEvent.ACTION_CANCEL: {
                resetTouch();
                return true;
            }
            default:
                return super.onTouchEvent(event);
        }
    }

    private void resetTouch() {
        pressed = false;
        activePointerId = MotionEvent.INVALID_POINTER_ID;
        hover = new UprizeLauncher.Hit(UprizeLauncher.Ring.NONE, -1);
        ViewParent parent = getParent();
        if (parent != null) parent.requestDisallowInterceptTouchEvent(false);
        invalidate();
    }

    private void dispatchHit(UprizeLauncher.Hit hit) {
        if (hit == null || hit.ring == UprizeLauncher.Ring.NONE) return;
        performHapticFeedback(HapticFeedbackConstants.VIRTUAL_KEY);
        if (hit.ring == UprizeLauncher.Ring.CENTER) {
            if (listener != null) listener.onCenterVoiceTap();
        } else if (hit.ring == UprizeLauncher.Ring.INNER) {
            selectedDomain = hit.index;
            invalidate();
            if (listener != null) listener.onDomainSelected(hit.index);
        } else if (hit.ring == UprizeLauncher.Ring.OUTER) {
            UprizeLauncher.WedgeSpec w = UprizeLauncher.OUTER_WEDGES[hit.index];
            selectedDomain = UprizeLauncher.domainIndex(w.domain);
            invalidate();
            if (listener != null) listener.onWedgeActivated(hit.index);
        }
    }
}
