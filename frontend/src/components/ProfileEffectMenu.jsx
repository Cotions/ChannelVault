import { ProfileEffectMenu as VltProfileEffectMenu } from "vlt-ui";

export default function ProfileEffectMenu(props) {
  return (
    <VltProfileEffectMenu
      entityLabel="artist"
      agentPath="/profile-effects/agent"
      inlineStudio
      menuClassName="tag-picker-menu channel-status-menu"
      optionClassName="tag-picker-option"
      checkClassName="channel-status-check"
      textClassName="channel-status-option"
      labelClassName=""
      hintClassName="channel-status-hint"
      {...props}
    />
  );
}
