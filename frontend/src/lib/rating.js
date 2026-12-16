import { ratingBand as baseRatingBand, ratingStyle as baseRatingStyle } from "vlt-ui/rating";

export * from "vlt-ui/rating";

export function ratingBand(rating, settings) {
  return baseRatingBand(rating, settings, { defaultOn: true });
}

export function ratingStyle(rating, settings) {
  return baseRatingStyle(rating, settings, { defaultOn: true });
}
