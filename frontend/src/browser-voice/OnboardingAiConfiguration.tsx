import { AiSetupWizard } from "@/browser-voice/ai-setup/AiSetupWizard";

/** First run: the master account sets up AI with the AI setup wizard. Skipping leaves Vault as it
 *  is (without AI on a new install); AI setup stays available in Connections → AI & Voice. */
export function OnboardingAiConfiguration({ onDone }: { onDone: () => void }) {
  return <AiSetupWizard isOwner onDone={() => onDone()} />;
}
