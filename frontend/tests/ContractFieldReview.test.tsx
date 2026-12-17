import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import ContractFieldReview from "../src/components/ContractFieldReview";

afterEach(()=>{vi.unstubAllGlobals();});

it("requires explicit source confirmation and attestation before release",async()=>{
  const field={path:"/hotels/0/rates/0/dbl",value:120,refs:["P1:T1:R2:C3"],editable:true};
  const initial={revision:0,fields:[field],collections:{},decisions:{},releaseProblems:[],released:false,attestation:"Compare with complete original source."};
  const confirmed={...initial,revision:1,decisions:{[field.path]:{reviewer:"Reviewer",evidence:"Page 1 checked"}}};
  const fetchMock=vi.fn()
    .mockResolvedValueOnce(new Response(JSON.stringify(initial),{status:200}))
    .mockResolvedValueOnce(new Response(JSON.stringify(confirmed),{status:200}));
  vi.stubGlobal("fetch",fetchMock);
  render(<ContractFieldReview apiBase="/api" jobId="job"/>);
  fireEvent.change(screen.getByText("Reviewer name").querySelector("input")!,{target:{value:"Reviewer"}});
  fireEvent.change(screen.getByText("Reviewer credential").querySelector("input")!,{target:{value:"test-key"}});
  fireEvent.click(screen.getByText("Open review"));
  await screen.findByText("1 remaining");
  expect(screen.getByText("Approve and generate import ZIP")).toBeDisabled();
  fireEvent.click(screen.getByRole("checkbox",{name:`Select ${field.path}`}));
  fireEvent.change(screen.getByPlaceholderText("Source page or sheet/cell and what you checked"),{target:{value:"Page 1 checked"}});
  fireEvent.click(screen.getByText("Confirm 1 selected fields"));
  await screen.findByText("0 remaining");
  expect(screen.getByText("Approve and generate import ZIP")).toBeDisabled();
  fireEvent.click(screen.getByLabelText(initial.attestation));
  await waitFor(()=>expect(screen.getByText("Approve and generate import ZIP")).toBeEnabled());
  expect(fetchMock.mock.calls[1][1].headers["X-Review-Key"]).toBe("test-key");
  expect(JSON.parse(fetchMock.mock.calls[1][1].body).paths).toEqual([field.path]);
});
