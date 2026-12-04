import win32gui
import win32ui
import win32con
import math
from typing import NamedTuple
from PIL import Image, ImageGrab, ImageChops, ImageFilter
# import numpy as np # Removed to avoid dependency issues on Py 3.14
# import cv2 # Removed to avoid dependency issues on Py 3.14

import utils

ROCKET_LEAGUE_NAME = "Rocket League"

# Reference resolution (the resolution the template images were taken at)
REF_WIDTH = 1920
REF_HEIGHT = 1080

# The Position of the score box at 1080p
# (Left, Top, Right, Bottom)
REF_BOX = (790, 10, 855, 85) 
REF_BOX_WIDTH = REF_BOX[2] - REF_BOX[0]
REF_BOX_HEIGHT = REF_BOX[3] - REF_BOX[1]
# The Reference Box is NOT in the center. It is slightly to the left (Left team score?)
# We need to calculate how far from the center it is.
REF_SCREEN_CENTER_X = REF_WIDTH // 2
REF_BOX_CENTER_X = REF_BOX[0] + (REF_BOX_WIDTH // 2)
REF_OFFSET_FROM_CENTER = REF_BOX_CENTER_X - REF_SCREEN_CENTER_X  # Should be negative (~ -137.5)

DIFFERENCE_SIMILARITY_THRESHOLD = 0.90
SAVED_IMAGE_SIMILARITY_THRESHOLD = 0.55
MIN_WHITE_PIXELS = 300

IMAGES_AMOUNT = 21
IMAGES_DIR = "images"

def load_images():
    result = []

    for i in range(IMAGES_AMOUNT):
        img = Image.open(utils.full_path(IMAGES_DIR, f"{i}.png"))
        # Pre-process the saved images exactly like we process the live screenshot
        # This ensures they have the same Mode (L), Size, and Visual Features (Thresholded)
        # We also ensure they are the correct reference size
        img = img.resize((REF_BOX_WIDTH, REF_BOX_HEIGHT), Image.Resampling.LANCZOS)
        img = manipulate_image(img)
        result.append(img)

    return result



def get_windows_by_title(title_text, exact = False):
    def _window_callback(hwnd, all_windows):
        all_windows.append((hwnd, win32gui.GetWindowText(hwnd)))
    windows = []
    win32gui.EnumWindows(_window_callback, windows)
    if exact:
        return [hwnd for hwnd, title in windows if title_text == title]
    else:
        return [hwnd for hwnd, title in windows if title_text in title]

def is_foreground(bbox):
    return all([i >= 0 for i in bbox])

def manipulate_image(img, threshold=170, dilate=3):
    # Convert to grayscale
    img = img.convert("L")

    # Thresholding: pixels > threshold become white, the rest black
    img = img.point(lambda p: 255 if p > threshold else 0)

    # Dilation: MaxFilter makes white strokes thicker
    img = img.filter(ImageFilter.MaxFilter(dilate))

    return img


# Live screenshots use a higher cutoff than the saved digits: the current
# Rocket League HUD draws a dim "shadow" copy of each score digit, offset a few
# pixels. At 170 that shadow survives and doubles the digit, so no saved image
# matched well enough. 200 drops the shadow; the wider dilation restores the
# stroke thickness the saved digits have.
LIVE_THRESHOLD = 200
LIVE_DILATE = 5

# The score box position is only approximately right at non-1080p sizes
# (it was a few pixels off on a 3440x1440 ultrawide), so we grab a padded area
# and search for the best-aligned crop. Units: pixels at reference size.
SEARCH_PAD = 8
_calibrated_offset = {}   # (width, height, side) -> (dx, dy) of the best-aligned crop

def compare_images(img1, img2):
    """
    Calculate foreground Intersection over Union (IoU) between two binary images.
    - If the captured image doesn't contain a minimum number of white pixels
      (e.g., in game menus, loading screens, or podiums), returns 0.0 to prevent
      false matches against thin digits like '1'.
    - Returns IoU in the range [0.0, 1.0], where 1.0 is an exact match.
    """
    if img1.histogram()[255] < MIN_WHITE_PIXELS:
        return 0.0

    inter = ImageChops.multiply(img1, img2).histogram()[255]
    union = ImageChops.lighter(img1, img2).histogram()[255]
    return inter / union if union > 0 else 0.0


def _grab(box):
    """
    Screenshot just `box` (left, top, right, bottom) of the screen.
    ImageGrab.grab(bbox) captures the whole desktop and then crops, which took
    ~80 ms per read on a 3440x1440 screen and made goal sounds come late;
    copying only the box takes ~6 ms and gives the same pixels.
    """
    left, top, right, bottom = box
    w, h = right - left, bottom - top
    hdc = win32gui.GetWindowDC(0)
    src = win32ui.CreateDCFromHandle(hdc)
    mem = src.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(src, w, h)
    mem.SelectObject(bmp)
    try:
        mem.BitBlt((0, 0), (w, h), src, (left, top), win32con.SRCCOPY)
        return Image.frombuffer("RGB", (w, h), bmp.GetBitmapBits(True), "raw", "BGRX", 0, 1)
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        mem.DeleteDC()
        src.DeleteDC()
        win32gui.ReleaseDC(0, hdc)


def get_score_img(side="left"):
    """side: "left" (your team's score) or "right" (the other team's)."""
    hwnd = get_windows_by_title(ROCKET_LEAGUE_NAME)

    if not hwnd:
        raise RuntimeError(f"{ROCKET_LEAGUE_NAME} is not open")
    
    bbox = win32gui.GetWindowRect(hwnd[0])

    if not is_foreground(bbox):
        raise RuntimeError(f"{ROCKET_LEAGUE_NAME} is minimized or off-screen")

    # Calculate the exact pixel coordinates for the score based on the window size
    window_width = bbox[2] - bbox[0]
    window_height = bbox[3] - bbox[1]

    # Calculate Scale Factor based on Height (UI usually scales with height)
    scale = window_height / REF_HEIGHT

    # Calculate the actual size of the box on this screen
    current_box_width = int(REF_BOX_WIDTH * scale)
    current_box_height = int(REF_BOX_HEIGHT * scale)

    # Calculate Position relative to computer center
    center_x = window_width // 2
    
    # Apply the scaled offset to find where the box should be on this screen
    # The right box mirrors the left one around the screen center
    offset = REF_OFFSET_FROM_CENTER if side == "left" else -REF_OFFSET_FROM_CENTER
    scaled_offset = int(offset * scale)
    box_center_x = center_x + scaled_offset

    # Coordinates are: (Left, Top, Right, Bottom)
    crop_box = (
        box_center_x - (current_box_width // 2),    # Left
        int(REF_BOX[1] * scale),                    # Top
        box_center_x + (current_box_width // 2),    # Right
        int(REF_BOX[1] * scale) + current_box_height# Bottom 
    )

    # Grow the box by SEARCH_PAD (scaled) on every side so best_match() can
    # slide the crop around, then offset by the window position.
    pad = int(SEARCH_PAD * scale)
    final_box = (
        bbox[0] + crop_box[0] - pad,
        bbox[1] + max(0, crop_box[1] - pad),
        bbox[0] + crop_box[2] + pad,
        bbox[1] + crop_box[3] + pad
    )

    img = _grab(final_box)

    # Resize back to reference scale so it lines up with the saved images
    ref_size = (
        max(REF_BOX_WIDTH, round(img.width / scale)),
        max(REF_BOX_HEIGHT, round(img.height / scale)),
    )
    img = img.resize(ref_size, Image.Resampling.LANCZOS).convert("L")

    return img, (window_width, window_height, side)


class Reading(NamedTuple):
    similarity: float    # how well the best saved digit matches (0..1)
    digit: int           # that saved digit
    margin: float        # similarity lead over the second-best digit
    glyph: Image.Image   # thin black/white crop of the digit, for comparing live reads


def _score_at(region, dx, dy):
    """Reading for the reference-size crop at offset (dx, dy) of a thickened region."""
    crop = region.crop((dx, dy, dx + REF_BOX_WIDTH, dy + REF_BOX_HEIGHT))
    scores = sorted(((compare_images(crop, saved), i) for i, saved in enumerate(SAVED_IMAGES)), reverse=True)
    (best, best_idx), (second, _) = scores[0], scores[1]
    return Reading(best, best_idx, best - second, crop)


def read_region(gray, offsets=None):
    """
    Read a grayscale score-box area at reference scale (it may be padded).
    Returns (Reading, (x, y)) for the best-aligned crop among `offsets`
    (default: every position). Template matching uses the thickened image;
    Reading.glyph is the thin version at the same spot, because thickening
    merges strokes in small two-digit scores (15/16 and 18/19 became
    indistinguishable).
    """
    thick = manipulate_image(gray, LIVE_THRESHOLD, LIVE_DILATE)
    max_dx = thick.width - REF_BOX_WIDTH
    max_dy = thick.height - REF_BOX_HEIGHT
    if offsets is None:
        offsets = [(x, y) for x in range(max_dx + 1) for y in range(max_dy + 1)]

    best, best_pos = None, None
    for x, y in offsets:
        if 0 <= x <= max_dx and 0 <= y <= max_dy:
            r = _score_at(thick, x, y)
            if best is None or r.similarity > best.similarity:
                best, best_pos = r, (x, y)

    x, y = best_pos
    thin = gray.point(lambda p: 255 if p > LIVE_THRESHOLD else 0)
    thin = thin.crop((x, y, x + REF_BOX_WIDTH, y + REF_BOX_HEIGHT))
    return best._replace(glyph=thin), best_pos


def _pixels(img):
    return img.histogram()[255]


def glyph_difference(a, b, shift=2, tolerance=3):
    """
    How many pixels of stroke one thin digit glyph has that the other lacks
    (the larger of the two directions), allowing a couple of pixels of shift
    and 1 px of edge jitter. Measured: reads of the same settled digit differ
    by <= 2 px; the closest consecutive scores 0-20 (2/3, 5/6, 8/9, 15/16,
    18/19 differ by one short stroke) by >= 32 px. Overall overlap can't
    separate those: a live 2 and 3 overlap 84%. The saved digit images come
    from an older, thicker HUD font, so they can't tell them apart either;
    two live reads of the same HUD can.
    """
    best = None
    near_a = a.filter(ImageFilter.MaxFilter(tolerance))
    near_b_unmoved = b.filter(ImageFilter.MaxFilter(tolerance))
    for dx in range(-shift, shift + 1):
        for dy in range(-shift, shift + 1):
            moved = ImageChops.offset(b, dx, dy)
            near_b = ImageChops.offset(near_b_unmoved, dx, dy)
            missing = _pixels(ImageChops.multiply(a, ImageChops.invert(near_b)))
            added = _pixels(ImageChops.multiply(moved, ImageChops.invert(near_a)))
            d = max(missing, added)
            if best is None or d < best:
                best = d
    return best


def best_match(side="left"):
    """
    Read one score box ("left" or "right") from the screen and return a Reading.
    The first good read for a window size searches the whole padded area for
    the best-aligned crop and remembers it; later reads only check +-1 pixel
    around that spot, which keeps each tick cheap.
    Raises RuntimeError if Rocket League isn't visible.
    """
    gray, window_size = get_score_img(side)

    known = _calibrated_offset.get(window_size)
    offsets = None
    if known:
        cx, cy = known
        offsets = [(x, y) for x in range(cx - 1, cx + 2) for y in range(cy - 1, cy + 2)]

    reading, pos = read_region(gray, offsets)
    if not known and reading.similarity > SAVED_IMAGE_SIMILARITY_THRESHOLD:
        _calibrated_offset[window_size] = pos
    return reading


SAVED_IMAGES = load_images()
