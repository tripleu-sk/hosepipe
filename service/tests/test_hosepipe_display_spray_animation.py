import unittest
from unittest import mock

try:
    from PIL import Image
except ImportError:
    Image = None

from hosepipe.display.ui import Rect


class FakeCanvas:
    def __init__(self, colour):
        self.image = Image.new('RGB', (40, 40), colour)

    def copy_region(self, rect):
        return self.image.crop((rect.x, rect.y, rect.right, rect.bottom))

    def paste_region(self, rect, picture):
        self.image.paste(picture, (rect.x, rect.y))


@unittest.skipIf(Image is None, 'Pillow is missing')
class ComposedCacheTest(unittest.TestCase):
    def setUp(self):
        from hosepipe.display import spray_animation
        self.module = spray_animation
        self.rect = Rect(5, 5, 20, 20)

    def animation(self, canvas):
        return self.module.SprayAnimation(canvas, lambda *arguments: None, lambda: 0.0)

    def count_compositions(self, canvases):
        with mock.patch.object(self.module, '_overlay', wraps=self.module._overlay) as overlay:
            animation = self.animation(canvases[0])
            for canvas in canvases:
                animation._canvas = canvas
                animation.start((self.rect,))
        return overlay.call_count

    def test_a_redraw_with_the_same_picture_under_the_spray_keeps_the_composed_phase(self):
        self.assertEqual(self.count_compositions([FakeCanvas((10, 10, 10)), FakeCanvas((10, 10, 10))]), 1)

    def test_a_changed_picture_under_the_spray_composes_again(self):
        self.assertEqual(self.count_compositions([FakeCanvas((10, 10, 10)), FakeCanvas((90, 10, 10))]), 2)


if __name__ == '__main__':
    unittest.main()
