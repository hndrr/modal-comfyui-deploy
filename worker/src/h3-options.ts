// generate_h3 choices shared by the MCP schema and the dashboard forms.
export const H3_MAX_REFS = 16;
export const H3_MODES = ["fl2va", "ref2va", "image"] as const;
export const H3_PRESETS = ["fl2va_turbo8", "ref2va_pika6", "image_pdd6", "viggle_remake_swap", "viggle_remake_edit", "anyflow2_t2va", "anyflow2_ref2va"] as const;
export const H3_AUDIO = ["generate", "forced", "none"] as const;
export const H3_OUTPUT_FORMATS = ["mp4", "png", "jpg", "webp"] as const;
export const H3_QUANT_DIT = ["bf16", "int8", "w4a4", "w4a8", "nvfp4", "nvfp4a8"] as const;
export const H3_QUANT_VAE_VIDEO_DEC = ["int8", "int4", "int8:bf16", "fp16"] as const;
export const H3_QUANT_TEXT = ["int8", "int4", "w4a8", "w4a16", "nvfp4", "nvfp4a8"] as const;
export const H3_SAMPLERS = ["lcm", "euler", "piflow", "res_multistep", "res_2s"] as const;
export const H3_GPUS = ["auto", "RTX-PRO-6000", "L40S"] as const;
export const UPSCALE_MODELS = ["flashvsr", "relayvsr"] as const;
export const upscaleArgs = (choice:string) => choice==="relayvsr4" ? {model:"relayvsr",scale:4} : {model:choice};
