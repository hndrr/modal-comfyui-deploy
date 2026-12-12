// Compile against the header shipped with libh3 so Python need not mirror Tela's structs.
#include <h3/engine.h>

const uint8_t *relayvsr_render(h3_engine *engine, const uint8_t *rgb,
                               int count, int height, int width) {
    h3_inputs input = {
        .guide = rgb, .guide_frames = count, .guide_height = height, .guide_width = width,
        .guide_fps = 24.0f, .frames = count, .height = height * 2, .width = width * 2, .seed = 42,
    };
    h3_outputs output = {0};
    if (h3_render(engine, &input, &output) != 0 || output.frame_count != count ||
        output.width != input.width || output.height != input.height)
        return NULL;
    // Owned by the engine until the next render or close.
    return output.frames;
}
