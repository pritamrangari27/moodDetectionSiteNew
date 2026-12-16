/**
 * Client-side Facial Emotion Detection using MediaPipe Face Landmarker.
 * Runs completely in the browser (zero server image upload).
 */
import {
  FaceLandmarker,
  FilesetResolver,
} from "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/vision_bundle.mjs";

const WASM_URL =
  "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14/wasm";
const MODEL_URL =
  "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task";

let faceLandmarkerPromise = null;

async function getFaceLandmarker() {
  if (faceLandmarkerPromise) return faceLandmarkerPromise;

  faceLandmarkerPromise = (async () => {
    const filesetResolver = await FilesetResolver.forVisionTasks(WASM_URL);
    try {
      return await FaceLandmarker.createFromOptions(filesetResolver, {
        baseOptions: { modelAssetPath: MODEL_URL, delegate: "GPU" },
        outputFaceBlendshapes: true,
        runningMode: "IMAGE",
        numFaces: 1,
      });
    } catch {
      // Fallback to CPU delegate if WebGL/GPU is unavailable
      return await FaceLandmarker.createFromOptions(filesetResolver, {
        baseOptions: { modelAssetPath: MODEL_URL, delegate: "CPU" },
        outputFaceBlendshapes: true,
        runningMode: "IMAGE",
        numFaces: 1,
      });
    }
  })();

  return faceLandmarkerPromise;
}

function classifyBlendshapes(categories) {
  const s = {};
  for (const cat of categories) {
    s[cat.categoryName] = cat.score;
  }

  const avg = (a, b) => ((s[a] || 0) + (s[b] || 0)) / 2;

  const smile = avg("mouthSmileLeft", "mouthSmileRight");
  const frown = avg("mouthFrownLeft", "mouthFrownRight");
  const browDown = avg("browDownLeft", "browDownRight");
  const browInnerUp = s.browInnerUp || 0;
  const browOuterUp = avg("browOuterUpLeft", "browOuterUpRight");
  const eyeWide = avg("eyeWideLeft", "eyeWideRight");
  const eyeSquint = avg("eyeSquintLeft", "eyeSquintRight");
  const eyeBlink = avg("eyeBlinkLeft", "eyeBlinkRight");
  const jawOpen = s.jawOpen || 0;
  const noseSneer = avg("noseSneerLeft", "noseSneerRight");
  const mouthPress = avg("mouthPressLeft", "mouthPressRight");
  const mouthStretch = avg("mouthStretchLeft", "mouthStretchRight");
  const mouthUpperUp = avg("mouthUpperUpLeft", "mouthUpperUpRight");
  const mouthShrugLower = s.mouthShrugLower || 0;

  // Clear smile takes priority
  if (smile >= 0.30) {
    return {
      emotion: "Happy",
      confidence: Math.min(99, Math.round(68 + smile * 31)),
    };
  }

  const candidates = [
    {
      emotion: "Surprise",
      score:
        jawOpen * 1.1 +
        eyeWide * 1.2 +
        browOuterUp * 0.9 +
        browInnerUp * 0.45 -
        frown * 0.8,
    },
    {
      emotion: "Angry",
      score:
        browDown * 2.2 +
        eyeSquint * 0.5 +
        mouthPress * 0.5 +
        noseSneer * 0.3 -
        eyeBlink * 0.9 -
        jawOpen * 0.5,
    },
    {
      emotion: "Sad",
      score:
        frown * 2.0 +
        browInnerUp * 0.45 +
        mouthShrugLower * 0.6 +
        eyeBlink * 0.55 -
        browOuterUp * 0.8 -
        eyeWide * 1.2 -
        jawOpen * 1.2,
    },
    {
      emotion: "Disgust",
      score: noseSneer * 1.7 + mouthUpperUp * 0.6 + browDown * 0.2,
    },
    {
      emotion: "Fear",
      score: eyeWide * 1.0 + browInnerUp * 0.5 + mouthStretch * 0.8 - jawOpen * 0.3,
    },
  ];

  candidates.sort((a, b) => b.score - a.score);
  const best = candidates[0];

  const neutralCutoff = 0.09;
  const output =
    best.score < neutralCutoff
      ? {
          emotion: "Neutral",
          confidence: Math.min(96, Math.round(78 + (neutralCutoff - best.score) * 150)),
        }
      : {
          emotion: best.emotion,
          confidence: Math.min(99, Math.round(62 + Math.min(best.score, 0.8) * 45)),
        };

  console.log(
    "Mood debug:",
    JSON.stringify({
      detected: output.emotion,
      confidence: output.confidence,
      topCandidate: {
        emotion: best.emotion,
        score: +best.score.toFixed(3),
      },
      raw: {
        smile: +smile.toFixed(3),
        frown: +frown.toFixed(3),
        browDown: +browDown.toFixed(3),
        browInnerUp: +browInnerUp.toFixed(3),
        eyeSquint: +eyeSquint.toFixed(3),
        eyeBlink: +eyeBlink.toFixed(3),
        jawOpen: +jawOpen.toFixed(3),
        eyeWide: +eyeWide.toFixed(3),
        noseSneer: +noseSneer.toFixed(3),
      },
    })
  );

  return output;
}

function loadImageFromDataURL(dataURL) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("Invalid image"));
    img.src = dataURL;
  });
}

/**
 * Detect emotion from a canvas, video, image element, or base64 data URL.
 * Returns { emotion: string, confidence: number }.
 */
export async function detectMoodClientSide(input) {
  const landmarker = await getFaceLandmarker();
  const target =
    typeof input === "string" ? await loadImageFromDataURL(input) : input;

  const result = landmarker.detect(target);
  if (!result.faceBlendshapes || result.faceBlendshapes.length === 0) {
    return { emotion: "No face detected", confidence: 0 };
  }

  return classifyBlendshapes(result.faceBlendshapes[0].categories);
}

window.detectMoodClientSide = detectMoodClientSide;
// Pre-warm the MediaPipe model in the background after page load
window.addEventListener("load", () => {
  getFaceLandmarker().catch(() => {});
});
