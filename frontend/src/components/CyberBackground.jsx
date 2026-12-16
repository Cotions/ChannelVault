import { CyberBackground as VltCyberBackground } from "vlt-ui";

export default function CyberBackground(props) {
  return (
    <VltCyberBackground
      occludeSelector=".cv-shell"
      minFrameMs={1000 / 30 - 2}
      {...props}
    />
  );
}
