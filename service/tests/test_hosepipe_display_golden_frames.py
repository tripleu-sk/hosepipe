"""Every screen of scripts/profile_display.py must keep its exact pixels: the guard for speed work on the canvas.

The hashes were taken from the drawing code before it was optimised. They depend on the DejaVu files and on the
FreeType that Pillow uses, so a font or Pillow update may change them; a deliberate visual change updates them in
the same commit and says so.
"""
import hashlib
import importlib.util
import os
import sys
import unittest
from pathlib import Path

try:
    from PIL import Image
except ImportError:  # the development Python without Pillow: skip cleanly
    Image = None

from hosepipe.i18n import Translator, load_catalogs

if Image is not None:
    from hosepipe.display.canvas import DEFAULT_FONT_DIRECTORY, Canvas

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODULE_NAME = 'profile_display'
FONT_DIRECTORY_CANDIDATES = (os.environ.get('HOSEPIPE_TEST_FONT_DIRECTORY', ''), DEFAULT_FONT_DIRECTORY
                             if Image is not None else '')

FRAME_HASHES = {
    'home idle, upcoming': '7109551ecf0d6cdf84dc73eed72f4b1d305cf75b5717b54ea9a35cecca5787d3',
    'home running': '6f39e97030d4f5b25b4991a09ee4a55f8994d984bee91a33d34b5920cde195f9',
    'zones offset 0': '377a6a41f93a0a51ffe1adf42ece9a5c88077398565c1e24bace9e04ab9a7025',
    'zones offset 40': '0bd435fa4b5c631b4d31f5a4cedb907877c1855e49c2ee805c7b0144f42d4088',
    'zone idle': '4e87e50a1a0279e74185087b220ae680bbddbab4963c12db60683d942e6e6c4c',
    'zone running': '04f53d8df586c250c6429188fa463a542e75ed25810ba684fd6fb0bb744985ed',
    'programs': '5682f8d24078982b82ec4ca90e981ee4bf93259131c682fae944201aef57be6e',
    'program editor time': '44f42ae6e919ad00affd9e323791c36e25386e465adbfeaaa098afe97fb55216',
    'program editor zones': 'ebcc2f3ba14605d05f1a754d5721ff3a5272c3a136e1d8e94dab305a4be083ca',
    'program editor weather': '2f18c20d875d889240f5f9466b5c33394da2e62abf9af49a97f41c311ce108b9',
    'weather': '04f4a8b37f0444f527535d471e55224c3dc0e7be8bc3f17890d0c99eba84fe21',
    'settings': '4c0599adeab15e39210045f6df39d27417a7fd38dd3b6a88b88559a77147cc42',
    'clock by hand': '92efbe1b66e30e5793f32d0190ea94667c45b37ace660b926b2bd72c8d7b0271',
    'clock synchronised': 'b66c838d97c23779da5bdbc65f107ea58f23b8c0408635be8f767431289baf42',
    'setup done': '3b1ab4be64bc6e431e08398ab563bee24bbc938e80d90dc3eaef2215d8621565',
    'language in the setup': '603a924027a3c6bdc5b514f58011692663e15661316d6dd43a399e212cffe4cd',
    'unreachable': '0fc4ec2f03658bb23bcb81e536a13caa9a9efec64fb92c8627934d79927066b2',
    'keyboard abc': '94cc98feaf9f663a366d11caffa0f4ae53449e9cf357c0297c3f51f8b76a2cbf',
    'keyboard num': '14a7548ef415cfef0d7de353d60c4de1c34d36980be15ad6adeac2b42937c6f2',
    'keyboard acc': 'dadc73f620215cf9b0f4eac269360c014de4f9ba821a009aba276dc674167bbe',
    'network connected': 'b02a814bc68141b8521bd468440a297ffb22f99839df253f5ab68460b16edf35',
    'wifi list': '1688a027bfb93828fe686e83d29151e3ab987e495ed1272aba7397b2b378e7d0',
    'wifi working connecting': '2b2c9dff23498e97e019b29a055f7f0d8a5f52be9ce6f087ae7c3a181a9d7ac8',
    'keyboard passphrase hidden': 'a5851cfffe6b676b4144b0bea5f5c1bc2945799738d6ed49bec130a1f10bc201',
    'update writing': '1f8ae8fd7264ab645b911c2dd193220991a803828961cc76f3a5157e8f0fd5e1',
    'update applying while unreachable': 'a60b0577ac226b934d546b600b5ac8771a995f004ac7439360bdd87f6449a2c2',
    'update staged': 'ca710e56d4156adf58b3f9a06532b9e149201d6b253ad71e978fad6968a2b276',
    'update staged while watering': '700a2931fc0752b68c2cdf6d15c10b6e479796287d352e725fe6a92d2cb4f019',
    'update verifying': '9356b8e6e010b28d201d8cac56e2b241c5de0c0fa1f8d7f479323e2faac8fd43',
    'update confirmed': 'e5cdda5d070207a4a4c234d90db12a69d3e227e49dbe97b367d40e66ee9c32d2',
    'update rolled back': '34515de6e1b307014834a25b3a1f8b03f4b691bd49ee2cdf885bc5c9a3cf57aa',
}


def find_font_directory():
    for directory in FONT_DIRECTORY_CANDIDATES:
        if directory and all(os.path.isfile(os.path.join(directory, name))
                             for name in ('DejaVuSans.ttf', 'DejaVuSans-Bold.ttf')):
            return directory
    return None


def load_profiler():
    path = REPOSITORY_ROOT / 'scripts' / 'profile_display.py'
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    module = importlib.util.module_from_spec(spec)
    # @dataclass looks its module up in sys.modules, so the module must be registered while it runs.
    sys.modules[MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[MODULE_NAME]
        raise
    return module


FONT_DIRECTORY = find_font_directory() if Image is not None else None
needs_pillow_and_fonts = unittest.skipIf(FONT_DIRECTORY is None, 'Pillow or the DejaVu Sans fonts are missing')
profiler = load_profiler() if FONT_DIRECTORY is not None else None


def frame_hash(canvas):
    return hashlib.sha256(canvas.image.tobytes()).hexdigest()


@needs_pillow_and_fonts
class SpraysThroughDrawScreenTest(unittest.TestCase):
    """The screens' spray rectangles must survive draw_screen's overlay step, or the display never animates."""

    def draw(self, name, **changes):
        import dataclasses
        from hosepipe.display.screens import draw_screen
        scene = next(scene for scene in profiler.scenes() if scene.name == name)
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        return draw_screen(canvas, scene.data, dataclasses.replace(scene.ui, **changes),
                           Translator(load_catalogs(), profiler.LANGUAGE))

    def test_a_watering_zone_keeps_its_sprays_on_home_and_on_the_zone_detail(self):
        self.assertTrue(self.draw('home running').sprays)
        self.assertTrue(self.draw('zone running').sprays)

    def test_nothing_waters_no_sprays(self):
        self.assertEqual(self.draw('home idle, upcoming').sprays, ())

    def test_an_open_confirmation_drops_the_sprays(self):
        scene = next(scene for scene in profiler.scenes() if scene.name == 'home running')
        program_id = scene.data.programs[0].id
        self.assertEqual(self.draw('home running', confirm_delete_program_id=program_id).sprays, ())


@needs_pillow_and_fonts
class GoldenFrameTest(unittest.TestCase):
    def setUp(self):
        self.translator = Translator(load_catalogs(), profiler.LANGUAGE)

    def test_every_screen_has_its_recorded_pixels(self):
        self.assertEqual({scene.name for scene in profiler.scenes()}, set(FRAME_HASHES))
        for scene in profiler.scenes():
            with self.subTest(scene.name):
                canvas = Canvas(font_directory=FONT_DIRECTORY)
                profiler.draw_scene(canvas, scene, self.translator)
                self.assertEqual(frame_hash(canvas), FRAME_HASHES[scene.name])

    def test_one_canvas_drawing_screen_after_screen_twice_never_shows_stale_content(self):
        canvas = Canvas(font_directory=FONT_DIRECTORY)
        for round_number in range(2):
            for scene in profiler.scenes():
                with self.subTest(round=round_number, scene=scene.name):
                    profiler.draw_scene(canvas, scene, self.translator)
                    self.assertEqual(frame_hash(canvas), FRAME_HASHES[scene.name])


if __name__ == '__main__':
    unittest.main()
