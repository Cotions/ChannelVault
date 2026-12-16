import { configureProfileEffects } from "vlt-ui/effects";
import {
  getProfileEffects, patchProfileEffects,
  saveCustomProfileEffect, deleteCustomProfileEffect,
  saveCustomBackgroundApi, deleteCustomBackgroundApi,
} from "./api";

configureProfileEffects({
  storageKey: "cv:profile-effects",
  eventName: "cv:profile-effects",
  api: {
    get: getProfileEffects,
    patch: patchProfileEffects,
    saveCustomEffect: saveCustomProfileEffect,
    deleteCustomEffect: deleteCustomProfileEffect,
    saveCustomBackground: saveCustomBackgroundApi,
    deleteCustomBackground: deleteCustomBackgroundApi,
  },
});

export * from "vlt-ui/effects";
