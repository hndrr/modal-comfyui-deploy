// Compile against the header shipped with libtela so Python need not mirror Tela's structs.
#include <tela/engine.h>

const uint8_t *relayvsr_render(tela_engine *engine, const uint8_t *rgb,
                               int count, int height, int width, int scale) {
    tela_inputs input = {
        .guide = rgb, .guide_frames = count, .guide_height = height, .guide_width = width,
        .guide_fps = 24.0f, .frames = count, .height = height * scale, .width = width * scale, .seed = 42,
    };
    tela_outputs output = {0};
    if (tela_render(engine, &input, &output) != 0 || output.frame_count != count ||
        output.width != input.width || output.height != input.height)
        return NULL;
    // Owned by the engine until the next render or close.
    return output.frames;
}
