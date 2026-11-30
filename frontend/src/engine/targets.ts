import { tdeeFromBmr, bmrKatchMcArdle, bmrMifflinStJeor, leanMassKg } from './tdee';
import type { ActivityLevel, Goal, Sex, Targets } from './types';

/** Energy value of a kg of body mass (≈7700 kcal). */
export const KCAL_PER_KG_BODYFAT = 7700;
export const DAYS_PER_WEEK = 7;

export const PROTEIN_PER_KG_CUT = 2.2;
export const PROTEIN_PER_KG_MAINTENANCE = 1.8;
export const FAT_PCT_OF_KCAL = 0.25;

/** Safety floors: 1500 male / 1200 female kcal/day. */
export const KCAL_FLOOR: Record<Sex, number> = { male: 1500, female: 1200 };

/** Where the pace slider starts for each goal (kg/week). */
export const DEFAULT_PACE_KG_WK: Record<Goal, number> = {
  cut: -0.5,
  recomp: -0.5,
  maintain: 0,
  bulk: 0.3,
};

/** kg/week rate → kcal/day delta (×7700 ÷ 7). */
export function paceToKcalDelta(paceKgWk: number): number {
  return Math.round((paceKgWk * KCAL_PER_KG_BODYFAT) / DAYS_PER_WEEK);
}

/** Force a slider pace into its goal's direction (cut/recomp ≤0, bulk ≥0, maintain 0). */
export function clampPaceKgWk(paceKgWk: number, goal: Goal): number {
  if (goal === 'maintain') return 0;
  if (goal === 'bulk') return Math.max(paceKgWk, 0);
  return Math.min(paceKgWk, 0);
}

export interface ComputeTargetsInput {
  sex: Sex;
  weightKg: number;
  heightCm: number;
  ageYears: number;
  activityLevel: ActivityLevel;
  goal: Goal;
  paceKgWk: number;
  /**
   * Optional body-fat % (0–100). When present, BMR uses Katch-McArdle with lean
   * mass instead of Mifflin-St Jeor.
   */
  bodyfatPct?: number | null;
  /**
   * Optional maintenance override (Phase 3 adaptive TDEE). When supplied, it
   * replaces the static BMR × activity estimate as the TDEE baseline; the goal
   * pace delta and kcal floors still apply.
   */
  tdeeOverride?: number | null;
}

export function computeTargets(input: ComputeTargetsInput): Targets {
  const { sex, weightKg, heightCm, ageYears, activityLevel, goal, paceKgWk, bodyfatPct, tdeeOverride } =
    input;

  const useKatch = bodyfatPct != null && bodyfatPct > 0 && bodyfatPct < 100;
  const bmr = useKatch
    ? bmrKatchMcArdle(leanMassKg(weightKg, bodyfatPct))
    : bmrMifflinStJeor(sex, weightKg, heightCm, ageYears);
  const tdee =
    tdeeOverride != null && tdeeOverride > 0 ? tdeeOverride : tdeeFromBmr(bmr, activityLevel);

  const effectivePaceKgWk = clampPaceKgWk(paceKgWk, goal);
  const paceDeltaKcal = paceToKcalDelta(effectivePaceKgWk);
  const targetKcal = Math.max(KCAL_FLOOR[sex], Math.round(tdee + paceDeltaKcal));

  const proteinPerKg = goal === 'cut' ? PROTEIN_PER_KG_CUT : PROTEIN_PER_KG_MAINTENANCE;
  const proteinG = Math.round(proteinPerKg * weightKg);
  const fatG = Math.round((targetKcal * FAT_PCT_OF_KCAL) / 9);
  const carbsG = Math.max(0, Math.round((targetKcal - proteinG * 4 - fatG * 9) / 4));

  return {
    bmr: Math.round(bmr),
    tdee: Math.round(tdee),
    targetKcal,
    effectivePaceKgWk,
    paceDeltaKcal,
    proteinG,
    carbsG,
    fatG,
  };
}

/**
 * Adaptive maintenance estimate from real data — Phase 3 accuracy upgrade.
 * Energy balance: `intake − Δweight × 7700 / days` over a rolling window (losing
 * weight → maintenance above intake). Self-corrects for metabolic adaptation and
 * logging error. Returns null until there is enough data.
 */
export function adaptiveTdee(intakeKcal: number[], weightsKg: number[]): number | null {
  if (intakeKcal.length < 3 || weightsKg.length < 2) return null;
  const avgIntake = intakeKcal.reduce((sum, v) => sum + v, 0) / intakeKcal.length;
  const days = weightsKg.length - 1;
  const delta = weightsKg[weightsKg.length - 1] - weightsKg[0];
  return Math.round(avgIntake - (delta * KCAL_PER_KG_BODYFAT) / days);
}