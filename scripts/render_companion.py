"""Render the Windows companion's 3D puppy into sprite sheets.

    python scripts/render_companion.py          # writes src/freefall/companion/*.png
    python scripts/render_companion.py idle     # only some states

An original chibi shiba-like puppy built from signed distance fields
(ellipsoids, tori, smooth unions) and sphere-traced with numpy. The geometry
is smooth; the fur is shading: procedural value noise in each part's own frame
(so it sticks to the puppy as it moves) bends the normal into soft directional
strands, varies the colour and draws wispy hair tips past the silhouette. The
coat is a red-orange with cream "urajiro" (muzzle, cheeks, brows, throat,
chest, belly, legs, the curl of the tail) blended by soft masks. Light is a
warm key with soft shadows, a cool fill, a back rim, sky and ground ambient
and ambient occlusion, in linear colour with a filmic tone curve. The face
(eyes with iris, pupil and catchlights, mouth, blush) is painted onto the head
per expression, and a soft contact shadow sits under the feet.

Each state is one loop of FRAMES[state] frames in a horizontal strip,
SIZE x SIZE pixels each, RGBA. The companion (src/freefall/companion) only
loads the PNGs: numpy is needed here, never at runtime.
"""

from __future__ import annotations

import math
import os
import sys
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

SIZE = 160  # pixels per frame
SS = 3  # supersampling per axis
EXTENT = 1.95  # half the view, in model units
CENTER_Y = 0.12
GROUND_Y = -1.46  # the floor the feet stand on (model units)
FUZZ = 0.08  # how far hair tips reach past the smooth surface
OUT = Path(__file__).resolve().parent.parent / "src" / "freefall" / "companion"

# Albedo, sRGB 0..1 (lit in linear light).
RED = (0.77, 0.35, 0.11)
RED_DARK = (0.50, 0.19, 0.06)
GOLD = (0.94, 0.63, 0.32)
CREAM = (0.98, 0.91, 0.79)
NOSE = (0.075, 0.062, 0.062)
TONGUE = (0.93, 0.42, 0.47)
EAR_PINK = (0.90, 0.58, 0.55)
COLLAR = (0.10, 0.36, 0.72)
TAG = (0.96, 0.74, 0.32)
EYE_LINE = (0.07, 0.04, 0.03)
IRIS_DARK = (0.16, 0.08, 0.035)
IRIS_AMBER = (0.74, 0.44, 0.14)
PUPIL = (0.012, 0.01, 0.01)
MOUTH = (0.34, 0.09, 0.11)
BLUSH = (1.00, 0.55, 0.52)
OUTLINE = (58, 32, 18)
SHADOW = (46, 30, 22)

# Materials and the frames their textures live in.
COAT, EAR_IN, NOSE_M, TONGUE_M, COLLAR_M, TAG_M = range(6)
BODY, HEAD, TAIL, EAR_L, EAR_R = range(5)


# ------------------------------------------------------------------ math
def rot_x(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[1, 0, 0], [0, c, -s], [0, s, c]])


def rot_y(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def rot_z(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]])


def local(p, pivot, rot):
    """Points into a part's frame: the part is turned by `rot` about `pivot`."""
    return (p - pivot) @ rot + pivot


def ellipsoid(p, center, radii):
    q = (p - center) / radii
    k0 = np.linalg.norm(q, axis=-1)
    k1 = np.linalg.norm(q / radii, axis=-1)
    return k0 * (k0 - 1.0) / np.maximum(k1, 1e-6)


def tapered_ellipsoid(p, center, radii, taper):
    """An ellipsoid that narrows toward its top: a rounded triangle (ears)."""
    q = p - center
    t = np.clip((q[..., 1] + radii[1]) / (2 * radii[1]), 0.0, 1.0)
    q = q.copy()
    q[..., 0] /= 1.0 - taper * t
    return ellipsoid(q, np.zeros(3), radii) * (1.0 - taper * 0.5)


def torus(p, center, major, minor):
    q = p - center
    xz = np.sqrt(q[..., 0] ** 2 + q[..., 2] ** 2) - major
    return np.sqrt(xz**2 + q[..., 1] ** 2) - minor


def ring_x(p, center, major, minor):
    """A torus standing in the y-z plane (its axis along x): the curled tail."""
    q = p - center
    yz = np.sqrt(q[..., 1] ** 2 + q[..., 2] ** 2) - major
    return np.sqrt(yz**2 + q[..., 0] ** 2) - minor


# The tail: a fluffy curl on the back, turned a little toward the viewer.
TAIL_AT = np.array([0.30, -0.44, -0.68])
TAIL_TURN = rot_y(-0.5)


def smin(a, b, k):
    h = np.clip(0.5 + 0.5 * (b - a) / k, 0.0, 1.0)
    return b + (a - b) * h - k * h * (1.0 - h)


def smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0.0, 1.0)
    return t * t * (3 - 2 * t)


def mix(a, b, t):
    t = np.asarray(t)
    return a + (np.asarray(b) - a) * (t[..., None] if t.ndim else t)


def unit(v):
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-9)


# ------------------------------------------------------------------ noise
def _hash(x, y, z):
    h = (x * 0x8DA6B343 + y * 0xD8163841 + z * 0xCB1AB31F) & 0xFFFFFFFF
    h ^= h >> 15
    h = (h * 0x2C1B3C6D) & 0xFFFFFFFF
    h ^= h >> 12
    h = (h * 0x297A2D39) & 0xFFFFFFFF
    h ^= h >> 15
    return h.astype(np.float64) / 4294967296.0


def vnoise(p):
    """Smooth 3D value noise in 0..1."""
    i = np.floor(p)
    f = p - i
    i = i.astype(np.int64)
    u = f * f * f * (f * (f * 6 - 15) + 10)
    x, y, z = i[:, 0], i[:, 1], i[:, 2]
    ux, uy, uz = u[:, 0], u[:, 1], u[:, 2]

    def lerp(a, b, t):
        return a + (b - a) * t

    c = [[[_hash(x + a, y + b, z + cc) for cc in (0, 1)] for b in (0, 1)] for a in (0, 1)]
    return lerp(
        lerp(lerp(c[0][0][0], c[0][0][1], uz), lerp(c[0][1][0], c[0][1][1], uz), uy),
        lerp(lerp(c[1][0][0], c[1][0][1], uz), lerp(c[1][1][0], c[1][1][1], uz), uy),
        ux,
    )


def fur_height(p, flow):
    """Fur relief at local points `p`: long strands along `flow`, in soft clumps.
    Returns (strands, clumps), both about 0..1."""
    along = np.sum(p * flow, axis=-1, keepdims=True) * flow
    strand_p = (p - along) * 15.0 + along * 1.8
    strands = 0.65 * vnoise(strand_p) + 0.35 * vnoise(strand_p * 2.03 + 7.1)
    clumps = 0.6 * vnoise(p * 4.2 + 3.3) + 0.4 * vnoise(p * 8.7 + 1.7)
    return strands, clumps


# ------------------------------------------------------------------ the puppy
class Puppy:
    """One pose. `parts(p)` gives every part's distance, material and frame; `sdf(p)` the union."""

    def __init__(self, pose: dict):
        self.pose = pose
        self.bob = pose.get("bob", 0.0)
        self.squash = pose.get("squash", 0.0)
        self.head_pivot = np.array([0.0, -0.12, 0.05])
        self.head_rot = rot_z(pose.get("roll", 0.0)) @ rot_x(pose.get("pitch", 0.0)) @ rot_y(pose.get("yaw", 0.0))
        tail = pose.get("tail", 0.0)
        self.tail_pivot = np.array([0.0, -0.62, -0.50])
        self.tail_rot = rot_y(tail) @ rot_x(pose.get("tail_lift", 0.0))
        self.ears = []
        for side in (-1, 1):
            up = pose.get("ear_l" if side < 0 else "ear_r", 0.0)
            # Turned about the ear's base: `up` 0 relaxed (tips in a little),
            # 1 perked (upright, a little out), -1 flopped out to the side.
            tilt_in = 0.30 - 0.55 * up if up >= 0 else 0.30 + 1.6 * up
            rot = rot_z(side * tilt_in) @ rot_x(0.15 - 0.25 * up)
            self.ears.append((side, np.array([side * 0.50, 0.92, 0.0]), rot))

    def frame(self, p):
        """World points into the puppy's frame: bob, then squash about the feet."""
        q = p.copy()
        q[..., 1] -= self.bob
        sy, sxz = 1.0 + self.squash, 1.0 - 0.5 * self.squash
        foot = -1.45
        q[..., 1] = (q[..., 1] - foot) / sy + foot
        q[..., 0] /= sxz
        q[..., 2] /= sxz
        return q, min(sy, sxz)

    def head_local(self, q):
        return local(q, self.head_pivot, self.head_rot)

    def tail_local(self, q):
        return local(q, self.tail_pivot, self.tail_rot)

    def frames(self, q):
        """Every texture frame's local points and its rotation (local = model @ R)."""
        h = self.head_local(q)
        out = [(q, np.eye(3)), (h, self.head_rot), (self.tail_local(q), self.tail_rot)]
        for _, pivot, rot in self.ears:
            out.append((local(h, pivot, rot), self.head_rot @ rot))
        return out

    def parts(self, p):
        q, scale = self.frame(p)
        body = [
            ellipsoid(q, np.array([0, -0.74, -0.06]), np.array([0.60, 0.56, 0.58])),
            ellipsoid(q, np.array([0, -0.80, 0.22]), np.array([0.40, 0.42, 0.36])),
        ]
        for side in (-1, 1):
            body.append(ellipsoid(q, np.array([side * 0.29, -1.22, 0.27]), np.array([0.17, 0.24, 0.18])))
            body.append(ellipsoid(q, np.array([side * 0.40, -1.22, -0.30]), np.array([0.19, 0.23, 0.21])))
        t = self.tail_local(q)
        tail = ring_x(local(t, TAIL_AT, TAIL_TURN), TAIL_AT, 0.16, 0.115)
        h = self.head_local(q)
        head = [
            ellipsoid(h, np.array([0, 0.50, 0.04]), np.array([0.98, 0.84, 0.86])),
            ellipsoid(h, np.array([-0.42, 0.22, 0.40]), np.array([0.40, 0.33, 0.36])),
            ellipsoid(h, np.array([0.42, 0.22, 0.40]), np.array([0.40, 0.33, 0.36])),
            ellipsoid(h, np.array([0, 0.20, 0.76]), np.array([0.36, 0.26, 0.30])),
        ]
        ears = []
        for side, pivot, rot in self.ears:
            e = local(h, pivot, rot)
            outer = tapered_ellipsoid(e, np.array([side * 0.55, 1.20, -0.02]), np.array([0.28, 0.40, 0.11]), 0.7)
            inner = tapered_ellipsoid(e, np.array([side * 0.55, 1.16, 0.06]), np.array([0.16, 0.27, 0.05]), 0.7)
            ears.append((outer, inner, EAR_L if side < 0 else EAR_R))
        nose = ellipsoid(h, np.array([0, 0.32, 1.05]), np.array([0.12, 0.085, 0.08]))
        # Union: soft joins inside each group, then head on body.
        d_body = body[0]
        for d in body[1:]:
            d_body = smin(d_body, d, 0.10)
        d_body = smin(d_body, tail, 0.10)
        d_head = head[0]
        for d in head[1:]:
            d_head = smin(d_head, d, 0.07)
        for outer, inner, _ in ears:
            d_head = smin(smin(d_head, outer, 0.07), inner, 0.07)
        total = smin(d_body, d_head, 0.08)
        total = smin(total, nose, 0.02)
        out = [(d, COAT, BODY) for d in body] + [(tail, COAT, TAIL)] + [(d, COAT, HEAD) for d in head]
        for outer, inner, g in ears:
            out += [(outer, COAT, g), (inner, EAR_IN, g)]
        out.append((nose, NOSE_M, HEAD))
        tongue = self.pose.get("tongue", 0.0)
        if tongue > 0.01:
            d_t = ellipsoid(h, np.array([0, 0.02 - 0.10 * tongue, 0.90]), np.array([0.10, 0.06 + 0.08 * tongue, 0.05]))
            total = smin(total, d_t, 0.02)
            out.append((d_t, TONGUE_M, HEAD))
        collar = torus(q, np.array([0, -0.20, 0.04]), 0.50, 0.072)
        tag = ellipsoid(q, np.array([0, -0.35, 0.575]), np.array([0.095, 0.095, 0.035]))
        total = np.minimum(total, np.minimum(collar, tag))
        out += [(collar, COLLAR_M, BODY), (tag, TAG_M, BODY)]
        return total * scale, out, q

    def sdf(self, p):
        return self.parts(p)[0]


# ------------------------------------------------------------------ the coat
def coat_albedo(puppy, q, frames, grp, n_loc, strands, clumps):
    """The shiba coat at surface points: red-orange with cream urajiro, soft edges."""
    nb = len(q)
    h = frames[HEAD][0]
    t = frames[TAIL][0]
    # Cream masks, one per frame, in that frame's coordinates.
    hx, hy, hz = h[:, 0], h[:, 1], h[:, 2]
    muzzle = smoothstep(1.5, 1.0, np.linalg.norm((h - [0, 0.20, 0.76]) / [0.36, 0.26, 0.30], axis=-1))
    bridge = smoothstep(0.30, 0.46, hy) * smoothstep(0.20, 0.06, np.abs(hx))  # red down the nose bridge
    muzzle = muzzle * (1 - bridge)
    cheeks = np.maximum(
        smoothstep(1.4, 1.0, np.linalg.norm((h - [-0.42, 0.22, 0.40]) / [0.40, 0.33, 0.36], axis=-1)),
        smoothstep(1.4, 1.0, np.linalg.norm((h - [0.42, 0.22, 0.40]) / [0.40, 0.33, 0.36], axis=-1)),
    )
    chin = smoothstep(0.34, 0.10, hy) * smoothstep(-0.35, 0.25, hz)
    # Pale brow marks, which also show the mood: (lift left, lift right, inner ends up).
    lift_l, lift_r, tilt = puppy.pose.get("brows", (0.0, 0.0, 0.0))
    brows = np.zeros(nb)
    for side, lift in ((-1, lift_l), (1, lift_r)):
        dx, dy = hx - side * 0.30, hy - 0.80 - lift
        brow = smoothstep(1.0, 0.3, np.hypot(dx / 0.10, (dy + tilt * side * dx) / 0.05))
        brows = np.maximum(brows, 0.75 * brow * (hz > 0.3))
    m_head = np.maximum.reduce([muzzle, cheeks, chin, brows])
    crown = smoothstep(0.85, 1.32, hy)
    qx, qy, qz = q[:, 0], q[:, 1], q[:, 2]
    chest = smoothstep(1.32, 0.98, np.linalg.norm((q - [0, -0.80, 0.22]) / [0.40, 0.42, 0.36], axis=-1))
    legs = np.maximum(
        smoothstep(1.5, 1.0, np.linalg.norm((q - [-0.29, -1.22, 0.27]) / [0.17, 0.24, 0.18], axis=-1)),
        smoothstep(1.5, 1.0, np.linalg.norm((q - [0.29, -1.22, 0.27]) / [0.17, 0.24, 0.18], axis=-1)),
    )
    paws = smoothstep(-1.27, -1.38, qy)
    inner_thigh = smoothstep(0.34, 0.18, np.abs(qx)) * smoothstep(-0.9, -1.1, qy)
    under = smoothstep(-0.15, -0.65, n_loc[:, 1])
    m_body = np.maximum.reduce([chest, legs, paws, inner_thigh, under * (grp == BODY)])
    saddle = smoothstep(0.0, 0.6, n_loc[:, 1] * (grp == BODY)) * smoothstep(0.15, -0.45, qz)
    # The tail's curl: cream on the outside of the ring and underneath, red at its heart.
    off = local(t, TAIL_AT, TAIL_TURN) - TAIL_AT
    outward = smoothstep(0.10, 0.27, np.hypot(off[:, 1], off[:, 2]))
    m_tail = 0.85 * outward * smoothstep(-0.2, 0.5, -n_loc[:, 1] + 0.6 * (off[:, 2] < 0))
    m = np.select([grp == HEAD, grp == TAIL, grp >= EAR_L], [m_head, m_tail, 0.0], m_body)
    dark = np.select([grp == HEAD, grp == TAIL, grp >= EAR_L], [crown, 0.3 * (1 - outward), 0.35], saddle)
    ear_y = np.zeros(nb)
    for g in (EAR_L, EAR_R):
        ear_y = np.where(grp == g, frames[g][0][:, 1], ear_y)
    dark = np.where(grp >= EAR_L, 0.25 + 0.55 * smoothstep(1.2, 1.55, ear_y), dark)  # darker ear tips
    # Soft, furry edges between the colours: the mask's edge is pushed by noise.
    m = m + 0.30 * (clumps - 0.5) + 0.22 * (strands - 0.5)
    cream = smoothstep(0.42, 0.72, m)
    gold = smoothstep(0.05, 0.45, m) * (1 - cream)
    red = mix(np.array(RED), RED_DARK, np.clip(dark + 0.35 * (0.5 - strands) * dark, 0, 1))
    red = mix(red, GOLD, 0.65 * gold)
    col = mix(red, CREAM, cream)
    shade = 0.82 + 0.28 * strands + 0.05 * clumps
    shade += (1 - shade) * 0.45 * cream  # cream fur is finer: less contrast
    return col * shade[:, None]


# ------------------------------------------------------------------ the face
def ring(x, y, cx, cy, r):
    """Distance from the circle about (cx, cy) of radius r."""
    return np.abs(np.hypot(x - cx, y - cy) - r)


def cover(sd, aa=0.009):
    """Coverage of a shape from its signed distance (negative inside), anti-aliased."""
    return np.clip(0.5 - sd / aa, 0.0, 1.0)


def paint(col, color, amount):
    col += (np.asarray(color) - col) * np.asarray(amount)[:, None]


def paint_face(pose, h, col, gloss, glow, eye_uv, catch):
    """Eyes, mouth and blush painted onto the head where it faces forward.
    `h`: hit points in the head's frame. `catch`: the two catchlights' centres
    in eye coordinates (from the lights). Changes the arrays in place."""
    x, y, z = h[..., 0], h[..., 1], h[..., 2]
    front = z > 0.35
    eyes = pose.get("eyes", "open")
    lx, ly = pose.get("look", (0.0, 0.0))
    blush = pose.get("blush", 0.35)
    for bx in (-0.58, 0.58):
        g = np.exp(-(((x - bx) / 0.15) ** 2) - ((y - 0.31) / 0.085) ** 2) * front
        paint(col, BLUSH, 0.55 * blush * g)
    for ex in (-0.36, 0.36):
        cx, cy = ex + 0.035 * lx, 0.54 + 0.035 * ly
        if eyes in ("open", "wide", "sad"):
            rx, ry = {"open": (0.11, 0.155), "wide": (0.125, 0.175), "sad": (0.105, 0.14)}[eyes]
            u, v = (x - cx) / rx, (y - cy) / ry
            rn = np.hypot(u, v)
            sd = (rn - 1.0) * rx
            if eyes == "sad":  # the upper lid droops toward the outer corner
                lid = y - (cy + 0.045 - 0.30 * np.sign(ex) * (x - cx))
                sd = np.maximum(sd, lid)
            # Dark rim, a little heavier on top, then the eye itself.
            paint(col, EYE_LINE, front * cover(sd - 0.020 - 0.012 * np.clip(v, 0, 1)))
            inside = front * cover(sd)
            pu, pv = u - 0.10 * lx, v - 0.10 * ly
            pr = np.hypot(pu, pv)
            iris = mix(np.array(IRIS_DARK), IRIS_AMBER, smoothstep(0.35, 0.95, pr) * smoothstep(0.35, -0.75, pv))
            iris = mix(iris, EYE_LINE, smoothstep(0.80, 1.0, rn))  # limbal ring
            iris = mix(iris, PUPIL, cover((pr - 0.55) * rx, 0.012))
            iris *= (0.55 + 0.45 * smoothstep(1.0, 0.2, v))[:, None]  # the lid's shadow on top
            paint(col, iris, inside)
            gloss[inside > 0.5] = 2.0
            eye_uv[inside > 0.5] = np.stack([u, v], -1)[inside > 0.5]
            big = 0.055 if eyes == "wide" else 0.047
            for (kx, ky), r, a in ((catch[0], big, 1.0), (catch[1], 0.023, 0.75)):
                dot = cover(np.hypot((u - kx) * rx, (v - ky) * ry) - r, 0.010) * inside
                if eyes == "sad":
                    dot = dot * cover(lid + 0.02)
                glow[:] = np.maximum(glow, a * dot)
            if eyes == "sad":  # the lid's edge
                paint(col, EYE_LINE, front * cover(np.abs(lid) - 0.014) * cover((rn - 1.15) * rx))
        elif eyes == "happy":  # ^ ^
            m = cover(ring(x, y, cx, cy - 0.06, 0.11) - 0.024) * (y > cy - 0.07) * front
            paint(col, EYE_LINE, m)
        elif eyes == "closed":  # sleeping: a soft downward arc with a lash line
            m = cover(ring(x, y, cx, cy + 0.07, 0.11) - 0.022) * (y < cy + 0.06) * front
            paint(col, EYE_LINE, m)
        elif eyes == "blink":
            m = cover(np.hypot(np.maximum(np.abs(x - cx) - 0.09, 0), y - cy + 0.01) - 0.020) * front
            paint(col, EYE_LINE, m)
    muzzle = z > 0.80
    mouth = pose.get("mouth", "smile")
    w = 0.015
    philtrum = muzzle * cover(np.maximum(np.abs(x) - w, np.maximum(y - 0.26, 0.14 - y)))
    if mouth == "smile":
        paint(col, EYE_LINE, philtrum)
        for mx in (-0.075, 0.075):
            paint(col, EYE_LINE, muzzle * cover(ring(x, y, mx, 0.15, 0.075) - w) * (y < 0.15))
    elif mouth == "open":
        paint(col, EYE_LINE, philtrum)
        sd = np.hypot(x / 0.12, (y - 0.07) / 0.085) - 1.0
        m = muzzle * cover(sd * 0.085) * (y < 0.15)
        inner = mix(np.array(MOUTH), (0.18, 0.04, 0.05), smoothstep(0.0, 0.12, y))
        paint(col, inner, m)
        paint(col, TONGUE, m * smoothstep(0.05, 0.02, y))
        paint(col, EYE_LINE, muzzle * cover(np.abs(sd * 0.085) - 0.010) * (y < 0.15) * (y > 0.03))
    elif mouth == "o":
        m = muzzle * cover(np.hypot(x, (y - 0.10) * 1.1) - 0.045)
        paint(col, MOUTH, m)
        paint(col, EYE_LINE, muzzle * cover(np.abs(np.hypot(x, (y - 0.10) * 1.1) - 0.045) - 0.008))
        paint(col, EYE_LINE, muzzle * cover(np.maximum(np.abs(x) - w, np.maximum(y - 0.26, 0.16 - y))))
    elif mouth == "sad":
        paint(col, EYE_LINE, muzzle * cover(ring(x, y, 0.0, 0.03, 0.08) - w) * (y > 0.05))
        paint(col, EYE_LINE, muzzle * cover(np.maximum(np.abs(x) - w, np.maximum(y - 0.26, 0.11 - y))))
    elif mouth == "flat":
        paint(col, EYE_LINE, muzzle * cover(np.maximum(np.abs(y - 0.12) - w, np.abs(x) - 0.07)))
        paint(col, EYE_LINE, muzzle * cover(np.maximum(np.abs(x) - w, np.maximum(y - 0.26, 0.12 - y))))


# ------------------------------------------------------------------ rendering
CAM = rot_x(0.16) @ rot_y(-0.42)  # model to camera: turned to face the bubble on its left, seen from a little above
# Lights, in camera space (x right, y up, z toward the viewer), then into the model's space.
KEY = unit(np.array([-0.55, 0.72, 0.55])) @ CAM
FILL = unit(np.array([0.80, -0.05, 0.45])) @ CAM
BACK = unit(np.array([0.55, 0.50, -0.70])) @ CAM
KEY_RGB = np.array([1.00, 0.88, 0.72]) * 2.1
FILL_RGB = np.array([0.42, 0.56, 0.95]) * 0.55
BACK_RGB = np.array([1.00, 0.90, 0.75]) * 1.1
SKY_RGB = np.array([0.55, 0.66, 0.90]) * 0.55
GROUND_RGB = np.array([0.55, 0.36, 0.22]) * 0.40
EXPOSURE = 1.0


def lin(c):
    return np.asarray(c, float) ** 2.2


def tonemap(x):
    """A filmic curve (ACES fit) from linear light to display sRGB."""
    x = x * EXPOSURE
    y = (x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14)
    return np.clip(y, 0, 1) ** (1 / 2.2)


def march(puppy, origin, direction):
    """Sphere tracing. Returns hit, t at the hit (or the closest approach) and the closest distance."""
    n = len(origin)
    t = np.full(n, 4.0 - 2.3)  # the puppy fits in a sphere of radius 2.3 about the origin
    hit = np.zeros(n, bool)
    best = np.full(n, np.inf)
    best_t = t.copy()
    active = np.ones(n, bool)
    for _ in range(100):
        idx = np.nonzero(active)[0]
        if not len(idx):
            break
        d = puppy.sdf(origin[idx] + direction * t[idx, None])
        closer = d < best[idx]
        best[idx[closer]] = d[closer]
        best_t[idx[closer]] = t[idx[closer]]
        t[idx] += d * 0.85
        done = d < 1e-3
        hit[idx[done]] = True
        gone = t[idx] > 4.0 + 2.3
        active[idx[done | gone]] = False
    best_t[hit] = t[hit]
    return hit, best_t, best


def normals(puppy, p):
    e = 1e-3
    k = np.array([[1, -1, -1], [-1, -1, 1], [-1, 1, -1], [1, 1, 1]], float)
    return unit(sum(kk * puppy.sdf(p + kk * e)[:, None] for kk in k))


def soft_shadow(puppy, p, n, light, k=7.0):
    o = p + n * 0.025
    res = np.ones(len(p))
    t = np.full(len(p), 0.03)
    active = np.ones(len(p), bool)
    for _ in range(18):
        idx = np.nonzero(active)[0]
        if not len(idx):
            break
        h = puppy.sdf(o[idx] + light * t[idx, None])
        res[idx] = np.minimum(res[idx], k * h / t[idx])
        t[idx] += np.clip(h, 0.03, 0.3)
        active[idx[(res[idx] < 0.02) | (t[idx] > 2.6)]] = False
    return smoothstep(0.0, 1.0, np.clip(res, 0, 1))


def shade(puppy, pose, p, normal, view, miss):
    """Colour and coverage of the puppy at surface points `p`. `miss`: by how
    much each ray missed the surface (0 for a hit), for the hair past the edge."""
    nb = len(p)
    _, parts, q = puppy.parts(p)
    dists = np.stack([d for d, _, _ in parts], axis=-1)
    mats = np.array([m for _, m, _ in parts])
    groups = np.array([g for _, _, g in parts])
    w = np.exp(-60.0 * (dists - dists.min(axis=-1, keepdims=True)))
    w /= w.sum(axis=-1, keepdims=True)
    nearest = dists.argmin(axis=-1)
    mat, grp = mats[nearest], groups[nearest]
    # Each point in its own part's frame, so the fur sticks to the puppy.
    frames = puppy.frames(q)
    rots = np.stack([r for _, r in frames])
    P = np.stack([f for f, _ in frames], axis=1)[np.arange(nb), grp]
    R = rots[grp]
    n_loc = np.einsum("ni,nij->nj", normal, R)
    flow = np.select(
        [(grp == HEAD)[:, None], (grp == BODY)[:, None]],
        [unit(P - [0, 0.22, 1.20]), np.broadcast_to(unit(np.array([0, -1.0, -0.45])), (nb, 3))],
        np.broadcast_to(np.array([0, 1.0, 0]), (nb, 3)),
    )
    flow = unit(flow - np.sum(flow * n_loc, -1, keepdims=True) * n_loc)
    strands, clumps = fur_height(P, flow)
    # Bump: the fur's relief bends the normal (finite differences in the local frame).
    eps = 0.008
    height = 0.85 * strands + 0.15 * clumps
    grad = []
    for ax in np.eye(3):
        s, c = fur_height(P + eps * ax, flow)
        grad.append((0.85 * s + 0.15 * c - height) / eps)
    grad = np.stack(grad, axis=-1)
    grad = np.einsum("nij,nj->ni", R, grad)
    grad -= np.sum(grad * normal, -1, keepdims=True) * normal
    is_coat = (mat == COAT) | (mat == EAR_IN)
    n = np.where(is_coat[:, None], unit(normal - 0.020 * grad), normal)
    tangent = np.einsum("nij,nj->ni", R, flow)
    # Albedo: the coat, then the other materials, blended where parts meet.
    coat = coat_albedo(puppy, q, frames, grp, n_loc, strands, clumps)
    e = np.zeros(nb)
    for g in (EAR_L, EAR_R):
        e = np.where(grp == g, frames[g][0][:, 1], e)
    ear_in = mix(np.array(EAR_PINK), CREAM, smoothstep(0.95, 1.30, e) * 0.7 + 0.3 * strands)
    nose_y = frames[HEAD][0][:, 1]
    nose = mix(np.array(NOSE), (0.17, 0.14, 0.14), smoothstep(0.30, 0.40, nose_y)) * (0.8 + 0.4 * clumps)[:, None]
    by_mat = {COAT: coat, EAR_IN: ear_in, NOSE_M: nose, TONGUE_M: np.broadcast_to(TONGUE, (nb, 3)),
              COLLAR_M: np.broadcast_to(COLLAR, (nb, 3)), TAG_M: np.broadcast_to(TAG, (nb, 3))}  # fmt: skip
    col = np.zeros((nb, 3))
    for m, c in by_mat.items():
        col += np.sum(w * (mats == m), axis=-1)[:, None] * c
    gloss = np.select([mat == NOSE_M, mat == TONGUE_M, mat == TAG_M, mat == COLLAR_M], [1.0, 0.8, 3.0, 0.35], 0.0)
    glow = np.zeros(nb)
    # The face, on the head's fur only.
    face = (grp == HEAD) & (mat == COAT)
    if face.any():
        h = frames[HEAD][0][face]
        hr = puppy.head_rot
        # Catchlights sit where the eye's dome would mirror each light.
        catch = []
        for light in (KEY, FILL):
            half = unit(light + view)
            catch.append(np.clip([half @ hr[:, 0] / 0.9, half @ hr[:, 1] / 0.9], -0.55, 0.55))
        f_col, f_gloss, f_glow = col[face], gloss[face], glow[face]
        eye_uv = np.zeros((len(h), 2))
        paint_face(pose, h, f_col, f_gloss, f_glow, eye_uv, catch)
        col[face], gloss[face], glow[face] = f_col, f_gloss, f_glow
        # The eye's dome bends its normal (for its wet highlight).
        bulge = np.einsum("nk,kj->nj", eye_uv * 0.6, hr[:, :2].T)
        n_face = n[face]
        n[face] = np.where((f_gloss == 2.0)[:, None], unit(normal[face] + bulge), n_face)
    # Hair past the silhouette: wisps where the strands are long enough.
    reach = FUZZ * np.clip(0.1 + 1.6 * (clumps - 0.3) + 1.2 * (strands - 0.45), 0.05, 1.0)
    alpha = np.where(miss > 0, np.clip(1 - miss / reach, 0, 1) ** 1.2, 1.0)
    alpha = np.where(is_coat | (miss <= 0), alpha, 0.0)
    # ---- light
    albedo = lin(np.clip(col, 0, 1))
    ndl = np.sum(n * KEY, -1)
    shadow = soft_shadow(puppy, p, normal, KEY)
    ao = np.ones(nb)
    for i, step in enumerate((0.03, 0.08, 0.15, 0.25, 0.38)):
        ao -= (step - puppy.sdf(p + normal * step)) * (1.5 / (i + 1))
    ao = np.clip(ao, 0.3, 1.0)
    fur = is_coat.astype(float)
    wrap = np.where(is_coat, 0.45, 0.15)
    key = np.clip((ndl + wrap) / (1 + wrap), 0, 1) ** np.where(is_coat, 1.3, 1.0)
    # Light scattering in the fur warms the terminator.
    terminator = mix(np.array([1.0, 0.60, 0.42]), np.ones(3), smoothstep(-0.1, 0.55, ndl))
    key_rgb = KEY_RGB * key[:, None] * shadow[:, None] * mix(np.ones(3), terminator, fur)
    fill = np.clip((np.sum(n * FILL, -1) + 0.3) / 1.3, 0, 1)
    sky = np.clip(0.5 + 0.5 * n[:, 1], 0, 1)
    amb = mix(GROUND_RGB, SKY_RGB, sky) * ao[:, None]
    lit = albedo * (key_rgb + (FILL_RGB * fill[:, None] + amb) * (0.6 + 0.4 * ao[:, None]))
    # Rim from the back light: strongest on hair tips against the sky.
    nv = np.clip(np.sum(n * view, -1), 0, 1)
    rim = (1 - nv) ** 3 * np.clip(np.sum(n * BACK, -1) + 0.6, 0, 1.6) * (0.5 + 0.5 * ao)
    lit += (BACK_RGB * rim[:, None]) * mix(np.full((nb, 3), 0.25) * (gloss != 2.0)[:, None], albedo * 1.6 + 0.2, fur)
    # Sheen along the strands (Kajiya-Kay), and plain specular on the shiny bits.
    half = unit(KEY + view)
    th = np.sum(tangent * half, -1)
    sheen = np.sqrt(np.clip(1 - th**2, 0, 1)) ** 40 * shadow * fur * 0.12
    lit += sheen[:, None] * KEY_RGB * (0.4 + 0.6 * albedo)
    nh = np.clip(np.sum(n * half, -1), 0, 1)
    spec = np.select(
        [gloss == 2.0, gloss == 3.0, gloss > 0],
        [nh**300 * 0.8, nh**30 * 1.4 + nh**4 * 0.35, nh**50 * gloss * 0.9],
        0.0,
    )
    spec_rgb = np.where((gloss == 3.0)[:, None], albedo * 2.0, 1.0)
    lit += spec[:, None] * spec_rgb * (0.3 + 0.7 * shadow[:, None]) * KEY_RGB / 2.6
    rgb = tonemap(lit)
    rgb = np.where(glow[:, None] > 0, mix(rgb, np.ones(3), np.clip(glow, 0, 1) * 0.97), rgb)
    return rgb, alpha


def contact_shadow(puppy, origin, direction):
    """Darkness of the floor under the puppy where these rays meet it."""
    t = (GROUND_Y - origin[:, 1]) / direction[1]
    g = origin + direction * t[:, None]
    s = np.zeros(len(origin))
    near = np.hypot(g[:, 0], g[:, 2] + 0.1) < 1.3
    if near.any():
        d = np.maximum(puppy.sdf(g[near]), 0)
        lift = max(0.0, puppy.bob) / 0.22
        s[near] = (0.42 * np.exp(-d / 0.07) + 0.30 * np.exp(-d / 0.28)) * (1 - 0.45 * lift)
    return s


def render(pose: dict) -> Image.Image:
    n = SIZE * SS
    u = (np.arange(n) + 0.5) / n * 2 - 1
    xs, ys = np.meshgrid(u * EXTENT, -u * EXTENT + CENTER_Y)
    origin_cam = np.stack([xs, ys, np.full_like(xs, 4.0)], axis=-1).reshape(-1, 3)
    # Row vectors: camera = model @ CAM.T, so model = camera @ CAM.
    origin = origin_cam @ CAM
    direction = np.array([0.0, 0.0, -1.0]) @ CAM
    view = -direction
    puppy = Puppy(pose)
    hit, t, best = march(puppy, origin, direction)
    rgba = np.zeros((len(origin), 4))
    idx = np.nonzero(hit | (best < FUZZ))[0]
    if len(idx):
        p = origin[idx] + direction * t[idx, None]
        normal = normals(puppy, p)
        miss = np.where(hit[idx], 0.0, best[idx])
        p = p - normal * np.maximum(puppy.sdf(p), 0)[:, None]  # hair: shade the surface under it
        rgb, alpha = shade(puppy, pose, p, normal, view, miss)
        rgba[idx, :3] = rgb
        rgba[idx, 3] = alpha
    floor = contact_shadow(puppy, origin, direction)
    floor[hit] = 0.0
    core = hit.reshape(SIZE, SS, SIZE, SS).mean(axis=(1, 3))
    img = rgba.reshape(n, n, 4)
    pre = img.copy()
    pre[..., :3] *= pre[..., 3:4]
    pre = pre.reshape(SIZE, SS, SIZE, SS, 4).mean(axis=(1, 3))
    floor = floor.reshape(SIZE, SS, SIZE, SS).mean(axis=(1, 3))
    alpha = pre[..., 3:4]
    rgb = np.where(alpha > 0, pre[..., :3] / np.maximum(alpha, 1e-6), 0)
    sprite = Image.fromarray((np.concatenate([rgb, alpha], -1) * 255 + 0.5).astype(np.uint8), "RGBA")
    shadow = Image.new("RGBA", sprite.size, (*SHADOW, 0))
    shadow.putalpha(Image.fromarray((np.clip(floor, 0, 1) * 255 + 0.5).astype(np.uint8)))
    return outlined(sprite, shadow, Image.fromarray((core * 255 + 0.5).astype(np.uint8)))


def outlined(sprite: Image.Image, shadow: Image.Image, core: Image.Image) -> Image.Image:
    """A soft, thin outline around the puppy's body (`core`: not its wispy hair
    tips or its shadow), so it reads on light and dark screens."""
    core = core.filter(ImageFilter.GaussianBlur(0.6)).point(lambda v: 255 if v > 110 else 0)
    ring_a = core.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(0.8))
    line = Image.new("RGBA", sprite.size, (*OUTLINE, 0))
    line.putalpha(ring_a.point(lambda v: int(v * 0.55)))
    return Image.alpha_composite(Image.alpha_composite(shadow, line), sprite)


# ------------------------------------------------------------------ states
def wave(t, cycles=1.0, phase=0.0):
    return math.sin(2 * math.pi * (cycles * t + phase))


def pose_for(state: str, t: float) -> dict:
    """The pose at phase t (0..1) of a state's loop."""
    if state == "idle":
        return dict(bob=0.015 * wave(t), squash=0.012 * wave(t), tail=0.45 * wave(t), tail_lift=0.1,
                    ear_l=0.0, ear_r=0.0, roll=0.04 * wave(t, 1, 0.25), eyes="blink" if 0.62 < t < 0.70 else "open",
                    mouth="smile", blush=0.3)  # fmt: skip
    if state == "listening":
        return dict(bob=0.02 * wave(t, 2), squash=0.01 * wave(t, 2), tail=0.6 * wave(t, 2), tail_lift=0.25,
                    ear_l=1.0, ear_r=1.0 - 0.15 * (wave(t, 2) + 1), roll=0.16 * wave(t), yaw=0.05 * wave(t),
                    pitch=-0.06, eyes="wide", look=(0.0, 0.3), mouth="o" if 0.3 < t < 0.55 else "smile",
                    blush=0.45, brows=(0.035, 0.035, 0.0))  # fmt: skip
    if state == "working":
        hop = abs(wave(t, 2, 0)) * 0.12
        return dict(bob=hop, squash=-0.05 * math.cos(4 * math.pi * t), tail=0.8 * wave(t, 4), tail_lift=0.35,
                    ear_l=0.4 + 0.5 * wave(t, 2), ear_r=0.4 + 0.5 * wave(t, 2, 0.1), yaw=0.18 * wave(t),
                    pitch=0.05, eyes="open", look=(1.0 * wave(t), -0.3), mouth="open", tongue=0.8,
                    blush=0.4)  # fmt: skip
    if state == "asking":
        return dict(bob=0.015 * wave(t, 2), roll=0.30 + 0.04 * wave(t), tail=0.3 * wave(t, 2), tail_lift=0.15,
                    ear_l=1.0, ear_r=-0.3, eyes="wide", look=(0.4, 0.6), mouth="o", blush=0.5,
                    brows=(0.06, 0.0, 0.0))  # fmt: skip
    if state == "done":
        hop = max(0.0, wave(t, 1)) * 0.22
        return dict(bob=hop, squash=-0.06 * wave(t, 2), tail=0.9 * wave(t, 4), tail_lift=0.4, ear_l=0.8,
                    ear_r=0.8, roll=0.08 * wave(t), eyes="happy", mouth="open", tongue=1.0, blush=0.7)  # fmt: skip
    if state == "failed":
        return dict(bob=-0.04 + 0.01 * wave(t), squash=-0.02, tail=0.08 * wave(t), tail_lift=-0.5, ear_l=-1.0,
                    ear_r=-1.0, pitch=0.18, roll=-0.06, eyes="sad", look=(0.0, -0.6), mouth="sad",
                    blush=0.15, brows=(0.0, 0.0, 0.8))  # fmt: skip
    if state == "sleeping":
        return dict(bob=-0.03, squash=0.03 * wave(t), tail=0.0, tail_lift=-0.2, ear_l=-0.6, ear_r=-0.6,
                    pitch=0.22 + 0.03 * wave(t), roll=0.10, eyes="closed", mouth="smile", blush=0.4)  # fmt: skip
    raise ValueError(state)


FRAMES = {"idle": 24, "listening": 24, "working": 16, "asking": 16, "done": 16, "failed": 16, "sleeping": 24}


def _frame(job: tuple[str, int]) -> Image.Image:
    state, i = job
    return render(pose_for(state, i / FRAMES[state]))


def main(argv: list[str]) -> int:
    states = argv or list(FRAMES)
    OUT.mkdir(parents=True, exist_ok=True)
    # One frame per process: numpy runs each on one core, so keep BLAS to one thread too.
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    jobs = [(s, i) for s in states for i in range(FRAMES[s])]
    with Pool(max(1, (os.cpu_count() or 2) // 2)) as pool:
        frames = pool.map(_frame, jobs, chunksize=1)
    for state in states:
        n = FRAMES[state]
        sheet = Image.new("RGBA", (SIZE * n, SIZE))
        for i in range(n):
            sheet.paste(frames[jobs.index((state, i))], (i * SIZE, 0))
        path = OUT / f"{state}.png"
        sheet.save(path, optimize=True)
        print(f"{path.name}: {n} frames, {path.stat().st_size // 1024} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
