import win32gui
import math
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

    img = ImageGrab.grab(final_box)

    # Resize back to reference scale so it lines up with the saved images
    ref_size = (
        max(REF_BOX_WIDTH, round(img.width / scale)),
        max(REF_BOX_HEIGHT, round(img.height / scale)),
    )
    img = img.resize(ref_size, Image.Resampling.LANCZOS)

    return manipulate_image(img, LIVE_THRESHOLD, LIVE_DILATE), (window_width, window_height, side)


def _score_at(region, dx, dy):
    """Best (similarity, digit) for the reference-size crop at offset (dx, dy)."""
    crop = region.crop((dx, dy, dx + REF_BOX_WIDTH, dy + REF_BOX_HEIGHT))
    best, best_idx = -1.0, -1
    for i, saved in enumerate(SAVED_IMAGES):
        s = compare_images(crop, saved)
        if s > best:
            best, best_idx = s, i
    return best, best_idx


def best_match(side="left"):
    """
    Read one score box ("left" or "right") and return (similarity, digit index).
    The first good read for a window size searches the whole padded area for
    the best-aligned crop and remembers it; later reads only check +-1 pixel
    around that spot, which keeps each tick cheap.
    Raises RuntimeError if Rocket League isn't visible.
    """
    region, window_size = get_score_img(side)
    max_dx = region.width - REF_BOX_WIDTH
    max_dy = region.height - REF_BOX_HEIGHT

    known = _calibrated_offset.get(window_size)
    if known:
        cx, cy = known
        offsets = [(x, y) for x in range(cx - 1, cx + 2) for y in range(cy - 1, cy + 2)]
    else:
        offsets = [(x, y) for x in range(max_dx + 1) for y in range(max_dy + 1)]

    best = (-1.0, -1, None)
    for x, y in offsets:
        if 0 <= x <= max_dx and 0 <= y <= max_dy:
            s, idx = _score_at(region, x, y)
            if s > best[0]:
                best = (s, idx, (x, y))

    if not known and best[0] > SAVED_IMAGE_SIMILARITY_THRESHOLD:
        _calibrated_offset[window_size] = best[2]

    return best[0], best[1]
SAVED_IMAGES = load_images()
