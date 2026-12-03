// hls.js publishes its light build (no subtitles, DRM or alternate audio,
// which Vice never uses) without its own declarations. It is the same API.
declare module 'hls.js/light' {
  export * from 'hls.js';
  export {default} from 'hls.js';
}
