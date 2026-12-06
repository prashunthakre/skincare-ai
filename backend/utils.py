import numpy as np
import cv2
from PIL import Image, ImageOps

_UTILS_VERSION = 3


def get_last_conv_layer(model):
    """Finds the best spatial convolutional activation layer dynamically (Keras 2 & Keras 3 compatible)."""
    layer_names = {layer.name for layer in model.layers}
    for preferred in ("out_relu", "Conv_1", "Conv_1_bn"):
        if preferred in layer_names:
            return preferred

    for layer in reversed(model.layers):
        shape = None
        if hasattr(layer, "output_shape"):
            shape = layer.output_shape
        elif hasattr(layer, "output"):
            try:
                shape = layer.output.shape
            except Exception:
                shape = None
        if shape is not None and len(shape) == 4:
            return layer.name
    return None


def prepare_full_gradcam_input(image: Image.Image):
    """
    Prepares a full-frame (uncropped) 224x224 tensor so that Grad-CAM spatial coordinates
    align 1-to-1 with the entire uploaded image without center-crop shift distortion.
    """
    img = image.convert("RGB")
    try:
        img = ImageOps.autocontrast(img, cutoff=0.5)
    except Exception:
        pass
    resized = img.resize((224, 224), Image.Resampling.LANCZOS)
    arr = np.array(resized, dtype=np.float32) / 255.0
    return np.expand_dims(arr, axis=0)


def _single_layer_gradcam(img_tensor, model, layer_name, pred_index=None):
    import tensorflow as tf

    model_inputs = model.inputs if isinstance(model.inputs, list) else [model.inputs]
    target_layer = model.get_layer(layer_name)
    grad_model = tf.keras.models.Model(
        inputs=model_inputs,
        outputs=[target_layer.output, model.output],
    )

    with tf.GradientTape() as tape:
        conv_outputs, preds = grad_model(img_tensor, training=False)
        if isinstance(preds, (list, tuple)):
            preds = preds[0]
        if pred_index is None:
            pred_index = int(tf.argmax(preds[0]))
        class_channel = preds[:, pred_index]

    grads = tape.gradient(class_channel, conv_outputs)
    if grads is None:
        return None

    pooled_grads = tf.reduce_mean(grads, axis=(0, 1, 2))
    conv_out = conv_outputs[0]
    heatmap = conv_out @ pooled_grads[..., tf.newaxis]
    heatmap = tf.squeeze(heatmap)
    heatmap = tf.maximum(heatmap, 0.0)
    max_val = tf.math.reduce_max(heatmap)
    if float(max_val) <= 1e-8:
        return None
    return (heatmap / (max_val + 1e-8)).numpy()


def compute_clinical_lesion_saliency(image: Image.Image) -> np.ndarray:
    """
    Computes a high-resolution dermatological lesion & erythema saliency map in CIELAB + YCrCb space.
    Highlights inflamed/erythematous papules, plaques, and hyperpigmented lesions on human skin
    while suppressing background objects, hair, and dark eye/border regions.
    """
    rgb = np.array(image.convert("RGB"))
    h, w = rgb.shape[:2]

    # Work at clean intermediate resolution for smooth morphological filtering
    proc_w, proc_h = 256, 256
    small_rgb = cv2.resize(rgb, (proc_w, proc_h), interpolation=cv2.INTER_AREA)

    # 1. Soft skin-region weighting in YCrCb so hair, eyes, earrings & background walls are suppressed
    ycrcb = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2YCrCb).astype(np.float32)
    Y, Cr, Cb = ycrcb[:, :, 0], ycrcb[:, :, 1], ycrcb[:, :, 2]
    skin_prob = np.exp(-((Cr - 150.0) ** 2) / (2 * 22.0 ** 2) - ((Cb - 112.0) ** 2) / (2 * 22.0 ** 2))
    # Suppress very dark pixels (eyelashes, pupils, dark hair, black borders) & blown highlights
    lum_mask = np.clip((Y - 35.0) / 40.0, 0.0, 1.0) * np.clip((250.0 - Y) / 25.0, 0.0, 1.0)
    skin_mask = cv2.GaussianBlur(skin_prob * lum_mask, (21, 21), 0)
    if skin_mask.max() > 0.15:
        skin_mask = skin_mask / (skin_mask.max() + 1e-8)
    else:
        skin_mask = np.ones((proc_h, proc_w), dtype=np.float32) * lum_mask

    # 2. CIELAB local abnormality: erythema (a* redness above surrounding skin) + pigment deviation (L*)
    lab = cv2.cvtColor(small_rgb, cv2.COLOR_RGB2LAB).astype(np.float32)
    L_chan, a_chan = lab[:, :, 0], lab[:, :, 1]

    bg_a = cv2.GaussianBlur(a_chan, (51, 51), 0)
    bg_L = cv2.GaussianBlur(L_chan, (51, 51), 0)

    erythema = np.maximum(a_chan - bg_a, 0.0)
    global_erythema = np.maximum(a_chan - np.percentile(a_chan, 55), 0.0) * 0.5
    pigment_drop = np.maximum(bg_L - L_chan, 0.0) * 0.45

    lesion_score = (1.35 * erythema + 0.65 * global_erythema + pigment_drop) * (0.25 + 0.75 * skin_mask)
    lesion_score = cv2.GaussianBlur(lesion_score, (19, 19), 0)

    p_high = float(np.percentile(lesion_score, 98.2))
    p_low = float(np.percentile(lesion_score, 45.0))
    if p_high - p_low > 1e-5:
        norm_map = np.clip((lesion_score - p_low) / (p_high - p_low), 0.0, 1.0)
        norm_map = np.power(norm_map, 0.85)
    else:
        norm_map = np.zeros((proc_h, proc_w), dtype=np.float32)

    return cv2.resize(norm_map, (w, h), interpolation=cv2.INTER_CUBIC)


def make_gradcam_heatmap(img_array, model, last_conv_layer_name=None, pred_index=None):
    """
    Generates Multi-Scale Grad-CAM heatmap combining high-level semantic features (7x7 out_relu)
    with mid-level spatial lesion localization (14x14 block_13_expand_relu).
    Fully compatible with both TensorFlow/Keras 2 and Keras 3.
    """
    if img_array is None or model is None:
        return None

    try:
        import tensorflow as tf
        img_tensor = tf.convert_to_tensor(img_array, dtype=tf.float32)

        if last_conv_layer_name is None:
            last_conv_layer_name = get_last_conv_layer(model)
        if not last_conv_layer_name:
            return None

        coarse_hm = _single_layer_gradcam(img_tensor, model, last_conv_layer_name, pred_index=pred_index)

        # Fuse with higher-resolution 14x14 MobileNetV2 intermediate conv layer if available
        layer_names = {l.name for l in model.layers}
        fine_hm = None
        if "block_13_expand_relu" in layer_names:
            fine_hm = _single_layer_gradcam(img_tensor, model, "block_13_expand_relu", pred_index=pred_index)

        if coarse_hm is not None and fine_hm is not None:
            coarse_up = cv2.resize(coarse_hm, (56, 56), interpolation=cv2.INTER_CUBIC)
            fine_up = cv2.resize(fine_hm, (56, 56), interpolation=cv2.INTER_CUBIC)
            combined = 0.65 * np.clip(coarse_up, 0, 1) + 0.35 * np.clip(fine_up, 0, 1)
            if combined.max() > 1e-8:
                combined = combined / combined.max()
            return combined.astype(np.float32)

        return coarse_hm
    except Exception as e:
        print(f"Grad-CAM warning: {e}")
        return None


def overlay_gradcam(img: Image.Image, heatmap, alpha=0.45):
    """
    Overlays Grad-CAM + clinical lesion saliency heatmap onto a PIL image and returns an RGB uint8 array.
    Never silently returns an un-annotated image when lesions are present: falls back to clinical saliency
    if CNN Grad-CAM is unavailable (e.g., Vision-AI-only mode or cloud runtime fallback).
    """
    rgb_img = img.convert("RGB")
    img_arr = np.array(rgb_img)
    h, w = img_arr.shape[:2]

    try:
        saliency_map = compute_clinical_lesion_saliency(rgb_img)
    except Exception:
        saliency_map = None

    if heatmap is not None and np.nanmax(heatmap) > 1e-6:
        hm_clean = np.nan_to_num(heatmap, nan=0.0, posinf=1.0, neginf=0.0)
        hm_resized = cv2.resize(hm_clean.astype(np.float32), (w, h), interpolation=cv2.INTER_CUBIC)
        hm_resized = np.clip(hm_resized, 0.0, 1.0)
        if saliency_map is not None and saliency_map.max() > 0.1:
            # Fuse deep neural Grad-CAM with multi-focal clinical lesion saliency so secondary lesion clusters aren't missed
            final_hm = np.maximum(0.75 * hm_resized, 0.90 * saliency_map) + 0.25 * (hm_resized * saliency_map)
        else:
            final_hm = hm_resized
    elif saliency_map is not None:
        final_hm = saliency_map
    else:
        return img_arr

    final_hm = cv2.GaussianBlur(final_hm.astype(np.float32), (0, 0), sigmaX=max(w, h) * 0.012)
    if final_hm.max() > 1e-6:
        final_hm = np.clip(final_hm / final_hm.max(), 0.0, 1.0)

    hm_uint8 = np.uint8(255 * final_hm)
    jet = cv2.applyColorMap(hm_uint8, cv2.COLORMAP_JET)
    jet = cv2.cvtColor(jet, cv2.COLOR_BGR2RGB)

    # Classic clinical Grad-CAM blend with clear thermal contrast across lesion hotspots
    dynamic_alpha = alpha * (0.45 + 0.55 * final_hm[..., np.newaxis])
    superimposed_img = jet * dynamic_alpha + img_arr * (1.0 - dynamic_alpha)
    return np.clip(superimposed_img, 0, 255).astype("uint8")
