package com.aitherium.aither;

import android.animation.ValueAnimator;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RadialGradient;
import android.graphics.RectF;
import android.graphics.Shader;
import android.os.SystemClock;
import android.view.MotionEvent;
import android.view.View;
import android.view.animation.LinearInterpolator;

/**
 * Round-watch Tamagotchi canvas for the owner's AitherSprite:
 * - 4 segmented radial vital arcs hugging the circular bezel (Curiosity, Energy, Clarity, Bond)
 * - Soft-white Luminous Fairy center (white-hot starlight core, wide mood-tinted bloom,
 *   two pairs of translucent fluttering gossamer wings, 4-point starlight cross-glint, sparks)
 * - Tap anywhere on the fairy to pet (triggers wing-flutter burst + starlight ripple + callback)
 */
final class WearSpriteView extends View {
    private WearSprite sprite;
    private Runnable onPet;
    private ValueAnimator anim;
    private float phase;
    private long burstUntilMs;
    private int burstColor = 0xFF7CC8FF;

    private final Paint trackPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint arcPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint haloPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint wingFillPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint wingEdgePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint corePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint sparkPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Paint ripplePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final RectF arcRect = new RectF();
    private final Path wingPath = new Path();
    private final Path glintPath = new Path();

    WearSpriteView(Context c, WearSprite initial, Runnable onPet) {
        super(c);
        this.sprite = initial;
        this.onPet = onPet;
        setClickable(true);
        setContentDescription(initial != null ? initial.name + " luminous fairy — tap to pet" : "Sprite — tap to pet");

        trackPaint.setStyle(Paint.Style.STROKE);
        trackPaint.setStrokeCap(Paint.Cap.ROUND);
        trackPaint.setColor(0x22FFFFFF);

        arcPaint.setStyle(Paint.Style.STROKE);
        arcPaint.setStrokeCap(Paint.Cap.ROUND);

        wingFillPaint.setStyle(Paint.Style.FILL);
        wingEdgePaint.setStyle(Paint.Style.STROKE);
        wingEdgePaint.setColor(0xCCFFFFFF);

        corePaint.setStyle(Paint.Style.FILL);
        corePaint.setColor(Color.WHITE);

        sparkPaint.setStyle(Paint.Style.FILL);
        sparkPaint.setColor(Color.WHITE);

        ripplePaint.setStyle(Paint.Style.STROKE);
    }

    void update(WearSprite next) {
        this.sprite = next;
        if (next != null) {
            setContentDescription(next.name + " — " + next.moodLabel() + " — tap to pet");
        }
        invalidate();
    }

    void pulse(int color) {
        this.burstColor = color;
        this.burstUntilMs = SystemClock.uptimeMillis() + 950L;
        invalidate();
    }

    @Override
    protected void onAttachedToWindow() {
        super.onAttachedToWindow();
        if (anim == null) {
            anim = ValueAnimator.ofFloat(0f, (float) (Math.PI * 2.0));
            anim.setDuration(3600L);
            anim.setRepeatCount(ValueAnimator.INFINITE);
            anim.setInterpolator(new LinearInterpolator());
            anim.addUpdateListener(a -> {
                phase = (float) a.getAnimatedValue();
                invalidate();
            });
            anim.start();
        }
    }

    @Override
    protected void onDetachedFromWindow() {
        if (anim != null) {
            anim.cancel();
            anim = null;
        }
        super.onDetachedFromWindow();
    }

    @Override
    public boolean onTouchEvent(MotionEvent event) {
        if (event.getAction() == MotionEvent.ACTION_UP) {
            pulse(sprite != null ? sprite.auraColor() : 0xFF7CC8FF);
            performClick();
            if (onPet != null) onPet.run();
            return true;
        }
        return super.onTouchEvent(event);
    }

    @Override
    public boolean performClick() {
        return super.performClick();
    }

    @Override
    protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        int w = getWidth();
        int h = getHeight();
        if (w <= 0 || h <= 0) return;

        float cx = w * 0.5f;
        float cy = h * 0.5f;
        float radius = Math.min(w, h) * 0.46f;
        WearSprite s = sprite != null ? sprite : new WearSprite("Sprite", "egg", "curious", 0, 0, false, "", false, 0.8, 0.8, 0.8, 0.5);

        long now = SystemClock.uptimeMillis();
        boolean bursting = now < burstUntilMs;
        float burstFrac = bursting ? (1f - (burstUntilMs - now) / 950f) : 0f;

        // 1. 4-arc Tamagotchi radial vital bezel (Curiosity, Energy, Clarity, Bond)
        float stroke = Math.max(3f, radius * 0.065f);
        trackPaint.setStrokeWidth(stroke);
        arcPaint.setStrokeWidth(stroke);
        float pad = stroke * 0.8f;
        arcRect.set(cx - radius + pad, cy - radius + pad, cx + radius - pad, cy + radius - pad);

        double[] vals = {s.curiosity, s.energy, s.clarity, s.bond};
        int[] colors = {0xFF818CF8, 0xFFF59E0B, 0xFF38BDF8, 0xFFF472B6};
        float[] starts = {192f, 282f, 12f, 102f};
        float span = 66f;

        for (int i = 0; i < 4; i++) {
            canvas.drawArc(arcRect, starts[i], span, false, trackPaint);
            boolean low = WearSprite.needIsLow(vals[i], s.dormant);
            arcPaint.setColor(low ? 0xFFF87171 : colors[i]);
            arcPaint.setAlpha(s.dormant ? 96 : 235);
            float sweep = Math.max(4f, (float) (span * vals[i]));
            canvas.drawArc(arcRect, starts[i], sweep, false, arcPaint);
        }

        // 2. Soft starlight bloom (mood tints ONLY the outer halo)
        float bob = s.dormant ? 0f : (float) Math.sin(phase) * (radius * 0.045f);
        float fcy = cy + bob;
        int aura = s.auraColor();
        int auraMid = Color.argb(s.dormant ? 32 : 76, Color.red(aura), Color.green(aura), Color.blue(aura));
        int auraEdge = Color.argb(0, Color.red(aura), Color.green(aura), Color.blue(aura));
        float haloR = radius * (bursting ? 0.82f : 0.72f);
        haloPaint.setShader(new RadialGradient(
                cx, fcy, haloR,
                new int[]{s.dormant ? 0x44FFFFFF : 0xB8FFFFFF, auraMid, auraEdge},
                new float[]{0f, 0.42f, 1f},
                Shader.TileMode.CLAMP));
        canvas.drawCircle(cx, fcy, haloR, haloPaint);

        // 3. Expanding pet/care ripple
        if (bursting) {
            ripplePaint.setStrokeWidth(Math.max(2f, radius * 0.03f));
            ripplePaint.setColor(Color.argb(Math.round((1f - burstFrac) * 210),
                    Color.red(burstColor), Color.green(burstColor), Color.blue(burstColor)));
            canvas.drawCircle(cx, fcy, radius * (0.25f + burstFrac * 0.62f), ripplePaint);
        }

        // 4. Two pairs of translucent fluttering gossamer wings
        float flutterRate = s.dormant ? 0f : bursting ? 14f : 6f;
        float flap = s.dormant ? 0.85f : (0.72f + 0.28f * (float) Math.sin(phase * flutterRate));
        float wingW = radius * 0.56f;
        float wingH = radius * 0.24f * flap;

        wingFillPaint.setColor(Color.argb(s.dormant ? 45 : 108, 226, 244, 255));
        wingEdgePaint.setStrokeWidth(Math.max(1.2f, radius * 0.016f));
        wingEdgePaint.setAlpha(s.dormant ? 90 : 205);

        drawWingPair(canvas, cx, fcy - radius * 0.03f, wingW, wingH, -18f);
        drawWingPair(canvas, cx, fcy + radius * 0.06f, wingW * 0.70f, wingH * 0.72f, 22f);

        // 5. 4-point starlight cross-glint
        float glint = radius * (bursting ? 0.34f : 0.26f);
        float pinch = radius * 0.035f;
        glintPath.reset();
        glintPath.moveTo(cx, fcy - glint);
        glintPath.lineTo(cx + pinch, fcy - pinch);
        glintPath.lineTo(cx + glint, fcy);
        glintPath.lineTo(cx + pinch, fcy + pinch);
        glintPath.lineTo(cx, fcy + glint);
        glintPath.lineTo(cx - pinch, fcy + pinch);
        glintPath.lineTo(cx - glint, fcy);
        glintPath.lineTo(cx - pinch, fcy - pinch);
        glintPath.close();
        corePaint.setAlpha(s.dormant ? 95 : 195);
        canvas.drawPath(glintPath, corePaint);

        // 6. Pure white-hot fairy core
        float coreR = radius * 0.115f;
        corePaint.setAlpha(s.dormant ? 130 : 255);
        canvas.drawCircle(cx, fcy, coreR, corePaint);

        // 7. Twinkling stardust motes
        if (!s.dormant) {
            float[][] motes = {
                    {-0.46f, -0.38f, 0f},
                    {0.48f, -0.34f, 1.4f},
                    {0.44f, 0.36f, 2.7f},
                    {-0.42f, 0.40f, 4.1f},
            };
            for (float[] m : motes) {
                float tw = 0.25f + 0.75f * Math.max(0f, (float) Math.sin(phase * 2f + m[2]));
                sparkPaint.setAlpha(Math.round(tw * 235));
                canvas.drawCircle(cx + m[0] * radius, cy + m[1] * radius, Math.max(1.5f, radius * 0.025f * tw), sparkPaint);
            }
        }
    }

    private void drawWingPair(Canvas canvas, float cx, float cy, float w, float h, float angleDeg) {
        // Right wing
        canvas.save();
        canvas.translate(cx + 2f, cy);
        canvas.rotate(angleDeg);
        wingPath.reset();
        wingPath.moveTo(0f, 0f);
        wingPath.cubicTo(w * 0.35f, -h * 1.15f, w * 0.92f, -h * 0.65f, w, 0f);
        wingPath.cubicTo(w * 0.85f, h * 0.78f, w * 0.32f, h * 0.55f, 0f, 0f);
        wingPath.close();
        canvas.drawPath(wingPath, wingFillPaint);
        canvas.drawPath(wingPath, wingEdgePaint);
        canvas.restore();

        // Left wing (mirrored)
        canvas.save();
        canvas.translate(cx - 2f, cy);
        canvas.scale(-1f, 1f);
        canvas.rotate(angleDeg);
        canvas.drawPath(wingPath, wingFillPaint);
        canvas.drawPath(wingPath, wingEdgePaint);
        canvas.restore();
    }
}
